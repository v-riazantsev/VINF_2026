# pyright: reportMissingImports=false
import argparse
from collections import defaultdict

import lucene
from java.lang import Double, Integer
from java.nio.file import Paths
from java.text import NumberFormat
from java.util import HashMap, Locale
from org.apache.lucene.analysis.en import EnglishAnalyzer
from org.apache.lucene.index import DirectoryReader
from org.apache.lucene.queryparser.flexible.standard import StandardQueryParser
from org.apache.lucene.queryparser.flexible.standard.config import PointsConfig, StandardQueryConfigHandler
from org.apache.lucene.search import BooleanClause, BooleanQuery, BoostQuery, IndexSearcher
from org.apache.lucene.search.similarities import BM25Similarity, ClassicSimilarity
from org.apache.lucene.store import FSDirectory

from indexer import ALL_FIELD
from lucene_indexer import DATE_FIELDS, NUMBER_FIELDS
from search import BM25_B, BM25_K1, print_results

BOOST_FIELDS = {
    "name": 3.0,            # the satellite's name: most likely the one we look for ('hubble')
    "purpose": 2.0,         # what it is for ('weather', 'communications')
    "mission": 2.0,         # what it does ('earth observation', 'navigation')
    "payload": 1.5,         # what it carries ('telescope', 'radar')
    "owner": 1.5,           # who runs it ('nasa', 'esa')
    "manufacturer": 1.5,    # who built it ('boeing', 'spacex')
    "launch_vehicle": 1.5,  # rocket ('falcon 9', 'soyuz')
    "launch_site": 1.5,     # where from ('baikonur', 'kennedy')
}


# the same parser settings for every part of the query, only the operator between words differs
def make_parser(operator):
    parser = StandardQueryParser(EnglishAnalyzer())
    parser.setDefaultOperator(operator)

    number_format = NumberFormat.getInstance(Locale.ROOT)  # reads '2000' and '0.5' as numbers
    points = HashMap()
    for field in NUMBER_FIELDS:
        points.put(field, PointsConfig(number_format, Double.class_))  # indexed as DoublePoint
    for field in DATE_FIELDS:
        points.put(field, PointsConfig(number_format, Integer.class_))  # indexed as IntPoint (yyyymmdd)
    parser.setPointsConfigMap(points)
    return parser


# Lucene query text -> Lucene query
# the parser picks the query type from the text:
#   hubble                        -> TermQuery
#   "space station"               -> PhraseQuery
#   hubbel~                       -> FuzzyQuery
#   tele*                         -> PrefixQuery
#   hubble -status:decayed        -> BooleanQuery
#   apogee_km:[2000 TO *]         -> DoublePoint range (number field)
#   launch_date:[19950101 TO 19951231] -> IntPoint range (date field)
#
# 'hubble telescope' -> +(+all:hubbl +all:telescop) ((name:hubbl name:telescop)^3.0) ((purpose:hubbl purpose:telescop)^2.0)
def build_query(text):
    query = BooleanQuery.Builder()
    # MUST: which documents match, every word in 'all' (AND), the same as without boost
    query.add(make_parser(StandardQueryConfigHandler.Operator.AND).parse(text, ALL_FIELD), BooleanClause.Occur.MUST)
    # SHOULD: not required, only adds score; OR, so every word found in the name counts on its own
    for field, boost in BOOST_FIELDS.items():
        bonus = make_parser(StandardQueryConfigHandler.Operator.OR).parse(text, field)
        query.add(BoostQuery(bonus, boost), BooleanClause.Occur.SHOULD)
    return query.build()


# Lucene document -> dict of its stored values, a missing field gives ''
def stored_values(doc):
    values = defaultdict(str)
    for field in doc.getFields():
        values[field.name()] = field.stringValue()
    return values


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--index_dir", type=str, required=False, default="./lucene_index", help="Directory produced by lucene_indexer.py")
    parser.add_argument("--query", type=str, required=True, help="Lucene query syntax")
    parser.add_argument("--method", type=str, required=False, default="bm25", choices=["tfidf", "bm25", "both"], help="Ranking method")
    parser.add_argument("--top", type=int, required=False, default=20, help="How many results to print")
    args = parser.parse_args()

    # starts Java, Lucene works only after this
    lucene.initVM()

    try:
        query = build_query(args.query)
    except lucene.JavaError as e:  # text Lucene can not parse, or a wrong number
        print(f"[!] {e}")
        return
    print(f"lucene:  {query}")  # the final query as Lucene sees it, after the analyzer

    # number / date fields used in the query, print_results shows them as extra columns
    filters = [(field, "", "") for field in NUMBER_FIELDS + DATE_FIELDS if field + ":" in args.query]

    searcher = IndexSearcher(DirectoryReader.open(FSDirectory.open(Paths.get(args.index_dir))))
    similarities = {"tfidf": ClassicSimilarity(), "bm25": BM25Similarity(BM25_K1, BM25_B)}
    methods = ["tfidf", "bm25"] if args.method == "both" else [args.method]

    for method in methods:
        searcher.setSimilarity(similarities[method])
        results = []  # [(norad_id, score)], like rank() in search.py
        docs = {}  # norad_id -> stored values, for print_results
        for hit in searcher.search(query, args.top).scoreDocs:
            values = stored_values(searcher.storedFields().document(hit.doc))
            docs[values["norad_id"]] = values
            results.append((values["norad_id"], hit.score))
        print_results(results, docs, filters, method, args.top, total=searcher.count(query))


if __name__ == "__main__":
    main()