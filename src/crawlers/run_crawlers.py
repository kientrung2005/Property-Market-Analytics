import argparse
import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from configs.settings import load_settings
from src.crawlers.bds123_crawler import Bds123Crawler
from src.crawlers.muaban_crawler import MuabanCrawler
from src.crawlers.nhatot_crawler import NhaTotCrawler
from src.crawlers.raw_listing import RawListing
from src.storage.s3_client import S3UploadError
from src.utils.listing_utils import serialize_listings

CRAWLERS = {
    "nhatot": NhaTotCrawler,
    "muaban": MuabanCrawler,
    "bds123": Bds123Crawler,
}

def main() -> int:
    parser = argparse.ArgumentParser(description="Run real estate crawlers and upload each source to S3.")
    parser.add_argument("--source", choices=("all", *CRAWLERS), default="all")
    parser.add_argument("--transaction", choices=("both", "sale", "rent"), default="both")
    parser.add_argument("--pages", type=int, default=1, help="Maximum pages per source and transaction type (default: 1).")
    parser.add_argument("--limit", type=int, help="Maximum listings per source and transaction type within those pages.")
    parser.add_argument("--s3-bucket", help="Override S3_BUCKET in .env.")
    parser.add_argument("--dry-run", action="store_true", help="Print JSON instead of uploading to S3.")
    args = parser.parse_args()
    if args.pages < 1 or (args.limit is not None and args.limit < 1):
        parser.error("--pages and --limit must be positive.")
    settings = None if args.dry_run else load_settings()
    bucket = (args.s3_bucket or settings.s3_bucket) if settings else None
    if not bucket and not args.dry_run:
        parser.error("Set S3_BUCKET in .env, pass --s3-bucket, or use --dry-run.")
    sources = tuple(CRAWLERS) if args.source == "all" else (args.source,)
    preview: list[RawListing] = []
    failed_sources = []
    for source in sources:
        crawler = CRAWLERS[source](transaction=args.transaction, pages=args.pages, limit=args.limit)
        print(f"Starting {crawler.name}.", file=sys.stderr, flush=True)
        try:
            records = crawler.run(bucket=bucket)
        except (OSError, S3UploadError, ValueError) as error:
            print(f"{crawler.name} failed: {error}", file=sys.stderr)
            failed_sources.append(source)
            continue
        print(f"Read {len(records)} {crawler.name} listings.", file=sys.stderr)
        if args.dry_run:
            preview.extend(records)

    if args.dry_run:
        sys.stdout.buffer.write(serialize_listings(preview))
    if failed_sources:
        print(f"Failed sources: {', '.join(failed_sources)}.", file=sys.stderr)
    return int(bool(failed_sources))

if __name__ == "__main__":
    raise SystemExit(main())
