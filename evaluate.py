# pyright: reportMissingImports=false
import argparse
import time

import lucene
from java.nio.file import Paths
from org.apache.lucene.index import DirectoryReader
from org.apache.lucene.search import IndexSearcher
from org.apache.lucene.search.similarities import BM25Similarity, ClassicSimilarity
from org.apache.lucene.store import FSDirectory

from indexer import FIELDS, avg_lengths
from lucene_search import build_query, stored_values
from search import BM25_B, BM25_K1, parse_query, rank, read_postings
from tsv_io import read_tsv

TOP = 10     # Google gives 10 results, we compare our first 10
DEPTH = 100  # how deep we look in our ranking for 10 different wiki articles
SYSTEMS = ["own tfidf", "own bm25", "lucene tfidf", "lucene bm25"]


# google.txt -> [(query, [url, ...])]
# '# 1 hubble space telescope' starts a query, every other line is one result
def read_gold(path):
    queries = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line.startswith("#"):
                queries.append((line.split(" ", 2)[2], []))  # '# 1 hubble space telescope' -> 'hubble space telescope'
            elif line:
                queries[-1][1].append(line)
    return queries


# ranked list + relevant set -> P@10, R@10, F1, AP, 11 point average precision
def metrics(ranked, relevant):
    tp = 0
    precisions_at_hits = []  # precision at every relevant result, for AP
    points = []  # (recall, precision) after every rank, for the 11 point interpolation
    for k, item in enumerate(ranked, 1):
        if item in relevant:
            tp += 1
            precisions_at_hits.append(tp / k)
        points.append((tp / len(relevant), tp / k))

    precision = tp / TOP
    recall = tp / len(relevant)
    f1 = 2 * precision * recall / (precision + recall) if tp else 0
    ap = sum(precisions_at_hits) / len(relevant)  # relevant results we did not find count as 0

    # interpolated precision at recall 0, 0.1, ..., 1.0 = the best precision at that recall or higher
    eleven = 0
    for j in range(11):
        eleven += max([p for r, p in points if r >= j / 10 - 1e-9], default=0)
    return {"tp": tp, "p": precision, "r": recall, "f1": f1, "ap": ap, "11pt": eleven / 11}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--keeptrack", type=str, required=False, default="./google_keeptrack.txt", help="Google results for site:keeptrack.space/satellite")
    parser.add_argument("--wiki", type=str, required=False, default="./google_wiki.txt", help="Google results for site:en.wikipedia.org")
    parser.add_argument("--index_dir", type=str, required=False, default="./index", help="Own index (indexer.py)")
    parser.add_argument("--lucene_dir", type=str, required=False, default="./lucene_index", help="Lucene index (lucene_indexer.py)")
    args = parser.parse_args()

    lucene.initVM()

    # own index, loaded once like in search.py
    doc_columns, doc_rows = read_tsv(f"{args.index_dir}/docs.tsv")
    docs = {d["norad_id"]: d for d in doc_rows}
    _, length_rows = read_tsv(f"{args.index_dir}/doc_lengths.tsv")
    lengths = {r["norad_id"]: {field: int(r[field]) for field in FIELDS} for r in length_rows}
    avg = avg_lengths(lengths)
    wiki_urls = {d["wiki_url"] for d in doc_rows if d["wiki_url"]}

    searcher = IndexSearcher(DirectoryReader.open(FSDirectory.open(Paths.get(args.lucene_dir))))
    similarities = {"tfidf": ClassicSimilarity(), "bm25": BM25Similarity(BM25_K1, BM25_B)}

    # query -> our ranking (NORAD IDs, best first) and the search time in ms
    def run(system, query):
        engine, method = system.split()
        start = time.perf_counter()
        if engine == "own":
            _, keywords = parse_query(query, doc_columns)
            postings = read_postings(f"{args.index_dir}/postings.tsv", keywords)
            norad_ids = [doc for doc, _ in rank(set(docs), keywords, postings, lengths, avg, method, "all")[:DEPTH]]
        else:
            searcher.setSimilarity(similarities[method])
            hits = searcher.search(build_query(query), DEPTH).scoreDocs
            norad_ids = [stored_values(searcher.storedFields().document(hit.doc))["norad_id"] for hit in hits]
        return norad_ids, (time.perf_counter() - start) * 1000

    run("lucene bm25", "warm up")  # the first Lucene search is slow (loading), it is not measured

    for kind, path in [("keeptrack", args.keeptrack), ("wiki", args.wiki)]:
        print(f"\n===== Google {kind} =====")
        totals = {system: {"p": 0, "r": 0, "f1": 0, "ap": 0, "11pt": 0, "ms": 0} for system in SYSTEMS}
        gold = read_gold(path)
        evaluated = 0  # queries with at least one relevant result, the averages are over these

        for query, urls in gold:
            # keeptrack: '.../satellite/06581' -> '6581' (no leading zeros, like norad_id); wiki: the URL itself
            if kind == "keeptrack":
                google = [str(int(url.split("/")[-1])) for url in urls]
            else:
                google = urls
            google = list(dict.fromkeys(google))  # duplicates removed, order kept
            # relevant = Google results that exist in our data, the others we can never return
            relevant = {g for g in google if g in (docs if kind == "keeptrack" else wiki_urls)}
            if not relevant:
                print(f"\n{query}\n  none of the Google results is in our data, the query is skipped")
                continue
            evaluated += 1

            for system in SYSTEMS:
                norad_ids, ms = run(system, query)
                # keeptrack: our first 10 satellites; wiki: our first 10 different articles
                if kind == "keeptrack":
                    ranked = norad_ids[:TOP]
                else:
                    ranked = list(dict.fromkeys(docs[n]["wiki_url"] for n in norad_ids if docs[n]["wiki_url"]))[:TOP]
                m = metrics(ranked, relevant)
                totals[system]["ms"] += ms
                for key in ["p", "r", "f1", "ap", "11pt"]:
                    totals[system][key] += m[key]

                if system == "lucene bm25":  # the final solution, printed query by query
                    print(f"\n{query}")
                    print(f"  google: {len(google)}, in our data: {len(relevant)}, tp: {m['tp']}")
                    print(f"  P@10 {m['p']:.2f}  R@10 {m['r']:.2f}  F1 {m['f1']:.2f}  AP {m['ap']:.2f}")
                    print(f"  google top 3: {google[:3]}")
                    print(f"  ours top 3:   {ranked[:3]}")

        # averages over all queries, one line per system
        print(f"\n{'system':14}{'P@10':>7}{'R@10':>7}{'F1':>7}{'MAP':>7}{'11pt':>7}{'ms':>7}")
        for system in SYSTEMS:
            t = {key: value / evaluated for key, value in totals[system].items()}
            print(f"{system:14}{t['p']:7.2f}{t['r']:7.2f}{t['f1']:7.2f}{t['ap']:7.2f}{t['11pt']:7.2f}{t['ms']:7.0f}")


if __name__ == "__main__":
    main()