import argparse
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from configs.settings import load_settings
from src.crawlers.base_crawler import BaseCrawler
from src.crawlers.bds123_crawler import Bds123Crawler
from src.crawlers.muaban_crawler import MuabanCrawler
from src.crawlers.nhatot_crawler import NhaTotCrawler
from src.crawlers.raw_listing import Listing
from src.storage.s3_client import S3UploadError
from src.utils.listing_utils import serialize_listings

CRAWLERS = {
    "nhatot": NhaTotCrawler,
    "muaban": MuabanCrawler,
    "bds123": Bds123Crawler,
}
DETAIL_WEIGHTS = {"nhatot": 1, "muaban": 2, "bds123": 4}

def allocate_workers(sources: tuple[str, ...], workers: int) -> dict[str, int]:
    allocation = dict.fromkeys(sources, 1)
    for _ in range(workers - len(sources)):
        source = max(sources, key=lambda name: DETAIL_WEIGHTS[name] / allocation[name])
        allocation[source] += 1
    return allocation

def allocate_page_workers(sources: tuple[str, ...], workers: int, *, both: bool) -> dict[str, int]:
    allocation = dict.fromkeys(sources, 1)
    if both:
        ranked = sorted(sources, key=DETAIL_WEIGHTS.__getitem__, reverse=True)
        for source in ranked[:max(0, workers - len(sources))]:
            allocation[source] = 2
    return allocation

def run_source(crawler: BaseCrawler, bucket: str | None) -> list[Listing] | None:
    count = crawler.detail_workers
    mode = "listing" if crawler.list_only else "detail"
    workers = "worker" if count == 1 else "workers"
    print(f"Starting {crawler.name} with {count} {mode} {workers}.", file=sys.stderr, flush=True)
    try:
        records = crawler.run(bucket=bucket)
    except InterruptedError:
        return None
    except (OSError, S3UploadError, ValueError) as error:
        print(f"{crawler.name} failed: {error}", file=sys.stderr, flush=True)
        return None
    print(f"Read {len(records)} {crawler.name} listings.", file=sys.stderr, flush=True)
    return records if bucket is None else []

def main() -> int:
    parser = argparse.ArgumentParser(description="Crawl all sale and rent listing pages from every source and upload to S3 by default.")
    parser.add_argument("--source", choices=("all", *CRAWLERS), default="all")
    parser.add_argument("--transaction", choices=("both", "sale", "rent"), default="both")
    pagination = parser.add_mutually_exclusive_group()
    pagination.add_argument("--pages", type=int, help="Maximum pages per source and transaction type (default: all pages).")
    pagination.add_argument("--all-pages", action="store_true", help="Follow source pagination until the end (default).")
    parser.add_argument("--limit", type=int, help="Maximum listings per source and transaction type within those pages.")
    parser.add_argument("--workers", type=int, help="Total crawl workers (default: 8 for details, 1 per source for --list-only).")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--list-only", dest="list_only", action="store_true", help="Collect fields from listing pages (default).")
    mode.add_argument("--details", dest="list_only", action="store_false", help="Fetch individual listing details as well.")
    parser.set_defaults(list_only=True)
    parser.add_argument("--s3-bucket", help="Override S3_BUCKET in .env.")
    parser.add_argument("--dry-run", action="store_true", help="Print JSON instead of uploading to S3.")
    args = parser.parse_args()
    sources = tuple(CRAWLERS) if args.source == "all" else (args.source,)
    default_workers = len(sources) if args.list_only else 8
    workers = default_workers if args.workers is None else args.workers
    if workers < 1 or (args.pages is not None and args.pages < 1) or (args.limit is not None and args.limit < 1):
        parser.error("--pages, --limit and --workers must be positive.")
    settings = None if args.dry_run else load_settings()
    bucket = (args.s3_bucket or settings.s3_bucket) if settings else None
    if not bucket and not args.dry_run:
        parser.error("Set S3_BUCKET in .env, pass --s3-bucket, or use --dry-run.")
    if args.list_only:
        allocation = allocate_page_workers(sources, workers, both=args.transaction == "both")
    else:
        allocation = allocate_workers(sources, workers)
    pages = None if args.all_pages else args.pages
    preview: list[Listing] = []
    failed_sources: list[str] = []
    with ThreadPoolExecutor(max_workers=min(workers, len(sources))) as executor:
        crawlers = {
            source: CRAWLERS[source](
                transaction=args.transaction, pages=pages, limit=args.limit, detail_workers=allocation[source],
                list_only=args.list_only,
            )
            for source in sources
        }
        jobs = {}
        try:
            for source, crawler in crawlers.items():
                jobs[source] = executor.submit(run_source, crawler, bucket)
            for source, job in jobs.items():
                records = job.result()
                if records is None:
                    failed_sources.append(source)
                else:
                    preview.extend(records)
        except KeyboardInterrupt:
            print("Stopping crawlers.", file=sys.stderr, flush=True)
            for crawler in crawlers.values():
                crawler.cancel()
            for job in jobs.values():
                job.cancel()
            return 130

    if args.dry_run:
        sys.stdout.buffer.write(serialize_listings(preview, list_only=args.list_only))
    if failed_sources:
        print(f"Failed sources: {', '.join(failed_sources)}.", file=sys.stderr)
    return int(bool(failed_sources))

if __name__ == "__main__":
    raise SystemExit(main())
