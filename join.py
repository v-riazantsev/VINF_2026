import argparse

from tsv_io import read_tsv, write_tsv

# wiki column -> column in the joined file
# a column keeptrack also has ('wiki_name' -> 'name') is merged with the keeptrack value, the others are new columns
WIKI_COLUMNS = {
    "wiki_name": "name",
    "wiki_mission_type": "purpose",
    "wiki_operator": "owner",
    "wiki_manufacturer": "manufacturer",
    "wiki_bus": "bus",
    "wiki_launch_rocket": "launch_vehicle",
    "wiki_launch_site": "launch_site",
    "wiki_launch_date": "launch_date",
    "wiki_launch_mass_kg": "launch_mass_kg",
    "wiki_dry_mass_kg": "dry_mass_kg",
    "wiki_url": "wiki_url",
    "wiki_decay_date": "decay_date",
    "wiki_power_w": "power_w",
    "wiki_mission_duration": "mission_duration",
    "wiki_text": "wiki_text",
}

# text columns: both values are kept; every other column (numbers, dates): the keeptrack value wins
TEXT_COLUMNS = ["name", "purpose", "owner", "manufacturer", "bus", "launch_vehicle", "launch_site"]


# '4371,04372' -> ['4371', '4372'], leading zeros dropped like in keeptrack's norad_id
def satcats(article):
    return [str(int(number)) for number in article["wiki_satcat"].split(",")]


# two texts -> one, nothing is repeated
# 'HST', 'Hubble Space Telescope' -> 'HST / Hubble Space Telescope'
# 'Lockheed', 'Lockheed Martin'   -> 'Lockheed Martin'
# 'SpaceX', 'SpaceX'              -> 'SpaceX'
def merge_text(a, b):
    if not a:
        return b
    if not b or b.lower() in a.lower():
        return a
    if a.lower() in b.lower():
        return b
    return a + " / " + b


# (norad_id, satellite or None, article or None) -> one row with every column
def merge_row(norad_id, sat, article, columns):
    row = dict.fromkeys(columns, "")
    if sat:
        row.update(sat)
    row["norad_id"] = norad_id
    if not article:
        return row

    for wiki_column, column in WIKI_COLUMNS.items():
        value = article[wiki_column]
        if column in TEXT_COLUMNS:
            row[column] = merge_text(row[column], value)
        elif not row[column]:
            row[column] = value  # keeptrack has no value (or no such column): take the wiki one

    # only in Wikipedia: keeptrack's derived columns are filled from the article
    if not sat:
        row["object_type"] = "payload"  # wiki articles are about spacecraft, not debris
        row["status"] = "decayed" if row["decay_date"] else ""
    return row


# both modes return (norad_id, satellite or None, article or None)

# local mode: dict SATCAT -> article, one lookup per satellite, the articles left over are added at the end
def run_local(satellites, wiki):
    # one article can list several SATCAT numbers ('4371,4372')
    # with two articles for one satellite the first one wins (wiki_sat.tsv is sorted by URL)
    by_satcat = {}
    for article in wiki:
        for satcat in satcats(article):
            by_satcat.setdefault(satcat, article)

    triples = []
    for sat in satellites:
        # pop: the article is taken out, so only articles without a satellite stay in by_satcat
        triples.append((sat["norad_id"], sat, by_satcat.pop(sat["norad_id"], None)))
    # full outer join: articles whose SATCAT is not in keeptrack are kept too
    for satcat, article in by_satcat.items():
        triples.append((satcat, None, article))
    return triples


# Spark mode: (norad_id, satellite) full outer join (satcat, article)
def run_spark(satellites, wiki):
    from pyspark.sql import SparkSession

    spark = SparkSession.builder.appName("join").getOrCreate()
    sc = spark.sparkContext
    # one (satcat, article) pair for every SATCAT number of every article
    articles = sc.parallelize(wiki).flatMap(lambda article: [(satcat, article) for satcat in satcats(article)])
    # two articles for one satellite: keep the first URL, like the local mode
    articles = articles.reduceByKey(lambda a, b: a if a["wiki_url"] < b["wiki_url"] else b)
    sats = sc.parallelize(satellites).map(lambda sat: (sat["norad_id"], sat))
    # fullOuterJoin keeps both sides: (norad_id, (satellite or None, article or None))
    triples = sats.fullOuterJoin(articles).map(lambda t: (t[0], t[1][0], t[1][1])).collect()
    spark.stop()
    return triples


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--satellites_tsv", type=str, required=False, default="./data_clean.tsv", help="TSV produced by extractor.py")
    parser.add_argument("--wiki_tsv", type=str, required=False, default="./wiki_sat.tsv", help="TSV produced by wiki_extractor.py")
    parser.add_argument("--output_tsv", type=str, required=False, default="./data_joined.tsv", help="Joined TSV")
    parser.add_argument("--mode", type=str, required=False, default="local", choices=["local", "spark"], help="local = one process, spark = distributed")
    args = parser.parse_args()

    sat_columns, satellites = read_tsv(args.satellites_tsv)
    _, wiki = read_tsv(args.wiki_tsv)
    # keeptrack columns + the wiki columns keeptrack does not have
    columns = sat_columns + [column for column in WIKI_COLUMNS.values() if column not in sat_columns]

    triples = run_local(satellites, wiki) if args.mode == "local" else run_spark(satellites, wiki)
    # Spark returns the rows in random order, sorting makes both modes write the same file
    triples.sort(key=lambda triple: int(triple[0]))

    rows = []
    both, only_keeptrack, only_wiki = 0, 0, 0
    for norad_id, sat, article in triples:
        rows.append(merge_row(norad_id, sat, article, columns))
        if sat and article:
            both += 1
        elif sat:
            only_keeptrack += 1
        else:
            only_wiki += 1
    write_tsv(args.output_tsv, columns, rows)

    print(f"rows: {len(rows)}, keeptrack + wiki: {both}, only keeptrack: {only_keeptrack}, only wiki: {only_wiki}")


if __name__ == "__main__":
    main()