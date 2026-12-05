"""CLI interface for RSS to WordPress automation."""

from __future__ import annotations

import hashlib
import sys
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import typer
from dotenv import load_dotenv

from rss_to_wp import __version__
from rss_to_wp.config import (
    AppSettings,
    FeedConfig,
    get_app_settings,
    load_feeds_config,
)
from rss_to_wp.feeds import (
    generate_entry_key,
    parse_entry_date,
    get_entry_content,
    get_entry_link,
    get_entry_title,
    parse_feed,
    pick_entries,
)
from rss_to_wp.feeds.golf import FEED as GOLF_FEED, unsupported_tie_method
from rss_to_wp.images import download_image, find_fallback_image, find_rss_image
from rss_to_wp.rewriter import OpenAIRewriter
from rss_to_wp.recent_coverage import candidates
from rss_to_wp.source_content import (
    MIN_SOURCE_LENGTH,
    clean_source_content,
    outside_warning_county,
    platform_placeholder_reason,
    publication_content_problem,
)
from rss_to_wp.storage import DedupeStore
from rss_to_wp.utils import get_logger, setup_logging, send_email_notification, build_summary_email
from rss_to_wp.wordpress import WordPressClient

# Load environment variables from .env file
load_dotenv()

app = typer.Typer(
    name="rss-to-wp",
    help="Automated RSS feed to WordPress publisher with AI rewriting.",
    add_completion=False,
)


def version_callback(value: bool) -> None:
    """Print version and exit."""
    if value:
        typer.echo(f"rss-to-wp version {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False,
        "--version",
        "-v",
        callback=version_callback,
        is_eager=True,
        help="Show version and exit.",
    ),
) -> None:
    """RSS to WordPress automation CLI."""
    pass


@app.command()
def run(
    config: Path = typer.Option(
        Path("feeds.yaml"),
        "--config",
        "-c",
        help="Path to feeds configuration file.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        "-n",
        help="Process feeds without publishing to WordPress.",
    ),
    single_feed: Optional[str] = typer.Option(
        None,
        "--single-feed",
        "-f",
        help="Process only a specific feed by name.",
    ),
    hours: int = typer.Option(
        48,
        "--hours",
        "-h",
        help="Time window in hours for entries (strictly enforced).",
    ),
) -> None:
    """Run the RSS to WordPress automation.

    Fetches RSS feeds, rewrites content, and publishes to WordPress.
    """
    # Load settings
    try:
        settings = get_app_settings()
    except Exception as e:
        typer.echo(f"Error loading settings: {e}", err=True)
        typer.echo("Make sure you have a .env file with required variables.", err=True)
        raise typer.Exit(1)

    # Setup logging
    logger = setup_logging(
        level=settings.log_level,
        log_file=settings.log_file,
    )

    logger.info(
        "starting_rss_to_wp",
        version=__version__,
        dry_run=dry_run,
        config=str(config),
    )

    # Load feeds config
    try:
        feeds_config = load_feeds_config(config)
    except FileNotFoundError:
        logger.error("config_not_found", path=str(config))
        raise typer.Exit(1)
    except Exception as e:
        logger.error("config_load_error", error=str(e))
        raise typer.Exit(1)

    feeds = feeds_config.feeds

    # Filter to single feed if specified
    if single_feed:
        feeds = [f for f in feeds if f.name.lower() == single_feed.lower()]
        if not feeds:
            logger.error("feed_not_found", name=single_feed)
            raise typer.Exit(1)

    logger.info("feeds_loaded", count=len(feeds))

    # Initialize components
    dedupe_store = DedupeStore()
    rewriter = OpenAIRewriter(
        api_key=settings.openai_api_key,
        model=settings.openai_model,
    )

    wp_client = None
    if not dry_run:
        wp_client = WordPressClient(
            base_url=settings.wordpress_base_url,
            username=settings.wordpress_username,
            password=settings.wordpress_app_password,
            default_status=settings.wordpress_post_status,
        )

    # Process each feed
    total_processed = 0
    total_skipped = 0
    total_errors = 0
    published_articles: list[dict] = []  # Track for email notification

    for feed_config in feeds:
        try:
            processed, skipped, errors = process_feed(
                feed_config=feed_config,
                settings=settings,
                dedupe_store=dedupe_store,
                rewriter=rewriter,
                wp_client=wp_client,
                dry_run=dry_run,
                hours=hours,
                logger=logger,
                published_articles=published_articles,  # Pass for tracking
            )
            total_processed += processed
            total_skipped += skipped
            total_errors += errors

            # Rate limit between feeds
            time.sleep(1)

        except Exception as e:
            logger.error(
                "feed_processing_error",
                feed=feed_config.name,
                error=str(e),
            )
            total_errors += 1
            continue

    # Summary
    logger.info(
        "run_complete",
        total_processed=total_processed,
        total_skipped=total_skipped,
        total_errors=total_errors,
    )

    # Send email notification ONLY if new articles were published
    if (not dry_run 
        and published_articles  # Only if there are new articles
        and settings.smtp_email 
        and settings.smtp_password 
        and settings.notification_email):
        try:
            subject, html_body = build_summary_email(
                processed_articles=published_articles,
                skipped_count=total_skipped,
                error_count=total_errors,
                site_name="TippahNews",
            )
            send_email_notification(
                smtp_email=settings.smtp_email,
                smtp_password=settings.smtp_password,
                to_email=settings.notification_email,
                subject=subject,
                html_body=html_body,
            )
        except Exception as e:
            logger.error("email_notification_error", error=str(e))

    # Only fail if nothing was processed AND nothing was skipped (complete failure)
    # Partial failures (some articles succeed, some fail) should not cause the run to fail
    if total_errors:
        typer.echo(f"::warning::Publisher recorded {total_errors} processing errors. See the per-feed results.")
    if total_errors > 0 and total_processed == 0 and total_skipped == 0:
        raise typer.Exit(1)


def process_feed(
    feed_config: FeedConfig,
    settings: AppSettings,
    dedupe_store: DedupeStore,
    rewriter: OpenAIRewriter,
    wp_client: Optional[WordPressClient],
    dry_run: bool,
    hours: int,
    logger,
    published_articles: Optional[list[dict]] = None,
) -> tuple[int, int, int]:
    """Process a single feed.

    Returns:
        Tuple of (processed_count, skipped_count, error_count)
    """
    logger.info("processing_feed", name=feed_config.name, url=feed_config.url)

    processed = 0
    skipped = 0
    errors = 0

    # Parse feed
    feed = parse_feed(feed_config.url)
    if feed is None:
        logger.error("feed_unavailable", name=feed_config.name)
        return (0, 0, 1)
    if not feed.entries:
        logger.info("feed_empty", name=feed_config.name)
        return (0, 0, 0)

    # Filter entries
    entries = pick_entries(
        entries=feed.entries,
        max_count=len(feed.entries),
        hours_window=hours,
        timezone=settings.timezone,
    )

    if not entries:
        logger.info("no_valid_entries", name=feed_config.name)
        return (0, 0, 0)

    logger.info("entries_to_process", name=feed_config.name, count=len(entries))

    attempts = 0
    for entry in entries:
        if attempts >= feed_config.max_per_run:
            break
        try:
            # Generate unique key
            entry_key = generate_entry_key(entry, feed_config.url)

            # Check if already processed
            if dedupe_store.is_processed(entry_key):
                logger.info(
                    "entry_skipped_duplicate",
                    key=entry_key,
                    title=get_entry_title(entry)[:50],
                )
                skipped += 1
                continue

            placeholder = platform_placeholder_reason(
                get_entry_title(entry), get_entry_content(entry)
            )
            if placeholder:
                logger.info("entry_skipped_platform_placeholder", key=entry_key, reason=placeholder)
                skipped += 1
                continue

            # Match the rewriter's existing guard without conflating missing source
            # text with a generation failure. Do not mark the GUID as processed:
            # the same item may gain a usable caption on a later feed fetch.
            source_text = clean_source_content(get_entry_content(entry))
            if feed_config.warning_county and outside_warning_county(source_text, feed_config.warning_county):
                logger.info(
                    "entry_skipped_outside_warning_county", key=entry_key, county=feed_config.warning_county
                )
                skipped += 1
                continue
            source_length = len(source_text)
            if source_length < MIN_SOURCE_LENGTH:
                logger.info(
                    "entry_skipped_insufficient_content",
                    key=entry_key,
                    title=get_entry_title(entry)[:50],
                    length=source_length,
                    minimum_length=MIN_SOURCE_LENGTH,
                )
                skipped += 1
                continue

            evidence = get_entry_title(entry) + "\n" + source_text
            hold_key = f"held:{entry_key}:{hashlib.sha256(evidence.encode()).hexdigest()}"
            if dedupe_store.is_processed(hold_key):
                skipped += 1
                continue
            announcement_key = None
            if feed_config.shared_announcements and len(source_text.split()) >= 12:
                published = parse_entry_date(entry)
                if published:
                    caption = " ".join(source_text.casefold().split())
                    day = published.astimezone(ZoneInfo(settings.timezone))
                    identity = f"{feed_config.shared_announcements}|{day.date()}|{caption}"
                    announcement_key = hashlib.sha256(identity.encode()).hexdigest()
                    if dedupe_store.announcement_seen(announcement_key, dry_run):
                        logger.info("shared_school_announcement_already_used", key=entry_key)
                        skipped += 1
                        continue

            # Process entry
            attempts += 1
            result = process_entry(
                entry=entry,
                feed_config=feed_config,
                settings=settings,
                rewriter=rewriter,
                wp_client=wp_client,
                dry_run=dry_run,
                logger=logger,
                publisher=(getattr(feed, "feed", {}) or {}).get("title", ""),
            )

            if result == {"skip": True}:
                if not dry_run:
                    dedupe_store.mark_processed(hold_key, feed_config.url, get_entry_title(entry), get_entry_link(entry) or "")
                skipped += 1
                continue
            if result:
                if not dry_run:
                    dedupe_store.mark_processed(
                        entry_key=entry_key,
                        feed_url=feed_config.url,
                        entry_title=get_entry_title(entry),
                        entry_link=get_entry_link(entry) or "",
                        wp_post_id=result.get("id"),
                        wp_post_url=result.get("link"),
                        announcement_key=announcement_key,
                    )
                elif announcement_key:
                    dedupe_store.preview_announcements.add(announcement_key)
                processed += 1
                
                # Track for email notification
                if published_articles is not None and result.get("link"):
                    published_articles.append({
                        "title": result.get("title", {}).get("rendered", get_entry_title(entry)),
                        "url": result.get("link"),
                        "feed_name": feed_config.name,
                    })
            else:
                errors += 1

            # Rate limit between entries
            time.sleep(1)

        except Exception as e:
            logger.error(
                "entry_processing_error",
                title=get_entry_title(entry)[:50],
                error=str(e),
            )
            errors += 1
            continue

    return (processed, skipped, errors)


def process_entry(
    entry,
    feed_config: FeedConfig,
    settings: AppSettings,
    rewriter: OpenAIRewriter,
    wp_client: Optional[WordPressClient],
    dry_run: bool,
    logger,
    publisher: str = "",
) -> Optional[dict]:
    """Process a single RSS entry.

    Returns:
        WordPress post data if successful, None otherwise.
    """
    title = get_entry_title(entry)
    content = get_entry_content(entry)
    link = get_entry_link(entry)

    logger.info("processing_entry", title=title[:50])

    # Also protect callers that invoke process_entry without process_feed.
    if len(clean_source_content(content)) < MIN_SOURCE_LENGTH or platform_placeholder_reason(
        title, content
    ):
        logger.info("entry_source_rejected", title=title[:50])
        return None

    # Rewrite with OpenAI
    rewritten = rewriter.rewrite(
        content=content,
        original_title=title,
        use_original_title=feed_config.use_original_title,
        **({"publisher": publisher} if publisher else {}),
    )

    if rewritten == {"skip": True}:
        logger.info("insufficient_news_for_publication", title=title[:80])
        return rewritten
    if not rewritten:
        logger.error("rewrite_failed", title=title[:50])
        return None

    problem = (
        publication_content_problem(rewritten.get("headline"), rewritten.get("body"))
        if isinstance(rewritten, dict)
        else "invalid_output_fields"
    )
    if problem:
        logger.error("rewrite_content_rejected", reason=problem)
        return None

    if feed_config.url == GOLF_FEED and unsupported_tie_method(content, rewritten):
        logger.info("golf_tie_method_unverified", title=title[:80])
        return {"skip": True}

    if not dry_run and wp_client and link and wp_client.check_duplicate_by_source_url(link):
        logger.info("entry_source_already_published", source_url=link)
        return {"skip": True}

    if not dry_run and wp_client and urlsplit(link or "").hostname in {
        "facebook.com", "www.facebook.com", "m.facebook.com", "fb.watch",
    }:
        related = candidates(rewritten["headline"], rewritten["body"], wp_client.recent_public_posts())
        if related:
            matched = rewriter.covered_event(title, clean_source_content(content),
                                            entry.get("published") or entry.get("updated"), related)
            if matched:
                logger.info("event_already_covered", existing_post_id=matched, source_url=link)
                return {"skip": True}

    # Find image
    featured_media_id = None
    image_result = None

    # Try RSS image first
    image_url = find_rss_image(entry, base_url=link or "")
    image_alt = ""

    if image_url:
        logger.info("using_rss_image", url=image_url)
        image_result = download_image(image_url)
        if image_result:
            image_bytes, filename, _ = image_result
            image_alt = title[:100]  # Use title as alt for RSS images
        else:
            image_url = None

    # Fallback to stock photos
    if not image_url:
        fallback = find_fallback_image(
            title=title,
            feed_name=feed_config.name,
            pexels_key=settings.pexels_api_key,
            unsplash_key=settings.unsplash_access_key,
        )
        if fallback:
            logger.info("using_fallback_image", source=fallback["source"])
            image_result = download_image(fallback["url"])
            if image_result:
                image_bytes, filename, _ = image_result
                image_alt = fallback["alt_text"]
            else:
                fallback = None

        if not fallback:
            logger.warning("no_image_available", title=title[:50])

    # Upload image to WordPress
    if not dry_run and wp_client and image_result:
        featured_media_id = wp_client.upload_media(
            image_bytes=image_bytes,
            filename=filename,
            alt_text=image_alt,
        )

    # Get/create category
    category_id = None
    if not dry_run and wp_client and feed_config.default_category:
        category_id = wp_client.get_or_create_category(feed_config.default_category)

    # Get/create tags
    tag_ids = []
    if not dry_run and wp_client and feed_config.default_tags:
        tag_ids = wp_client.get_or_create_tags(feed_config.default_tags)

    # Create post
    if dry_run:
        logger.info(
            "dry_run_would_publish",
            headline=rewritten["headline"][:50],
            body_length=len(rewritten["body"]),
            has_image=featured_media_id is not None or image_result is not None,
            category=feed_config.default_category,
            tags=feed_config.default_tags,
        )
        return {"id": 0, "link": "dry-run://not-published"}

    if not wp_client:
        return None

    post = wp_client.create_post(
        title=rewritten["headline"],
        content=rewritten["body"],
        excerpt=rewritten.get("excerpt", ""),
        category_id=category_id,
        tag_ids=tag_ids,
        featured_media_id=featured_media_id,
        source_url=link,
    )

    return post


@app.command()
def status() -> None:
    """Show status of processed entries."""
    logger = setup_logging()
    dedupe_store = DedupeStore()

    count = dedupe_store.get_processed_count()
    logger.info("processed_entries_count", count=count)

    recent = dedupe_store.get_recent_entries(limit=10)
    if recent:
        typer.echo("\nRecent entries:")
        for entry in recent:
            typer.echo(f"  - {entry['entry_title'][:60]}...")
            typer.echo(f"    Processed: {entry['processed_at']}")
            if entry.get("wp_post_url"):
                typer.echo(f"    URL: {entry['wp_post_url']}")


@app.command()
def clear_db(
    confirm: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm database clear without prompting.",
    ),
) -> None:
    """Clear the processed entries database."""
    if not confirm:
        confirm = typer.confirm("Are you sure you want to clear all processed entries?")

    if confirm:
        dedupe_store = DedupeStore()
        count = dedupe_store.clear_all()
        typer.echo(f"Cleared {count} entries from database.")
    else:
        typer.echo("Cancelled.")


if __name__ == "__main__":
    app()
