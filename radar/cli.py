from __future__ import annotations

import argparse
import getpass
import hashlib
import importlib.metadata
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .model import FeedError, assess_freshness, content_id, iso, select_alerts, timestamp, validate_feed
from .sources import SOURCES, collect
from .storage import ROOT, atomic_write, load_env, read_json, run_lock, write_json


def load_config(root: Path) -> dict:
    config = read_json(root / "config.json")
    if not isinstance(config, dict) or config.get("schema_version") != 1 or config.get("mode") != "INFORMATION_ONLY":
        raise FeedError("INVALID_CONFIGURATION")
    if not isinstance(config.get("source_ids"), list) or not all(s in SOURCES for s in config["source_ids"]) or len(set(config["source_ids"])) != len(config["source_ids"]):
        raise FeedError("INVALID_SOURCE_CONFIGURATION")
    reasons = config.get("disabled_source_reasons", {})
    if not isinstance(reasons, dict) or any(key not in SOURCES or not isinstance(value, str) or not value.strip() for key, value in reasons.items()):
        raise FeedError("INVALID_DISABLED_SOURCE_REASONS")
    if not isinstance(config.get("watchlist"), list) or not all(isinstance(s, str) and re.fullmatch(r"[A-Z0-9][A-Z0-9.\-]{0,14}", s) for s in config["watchlist"]):
        raise FeedError("INVALID_WATCHLIST")
    for key, maximum in (("lookback_hours", 168), ("max_feed_age_minutes", 1440)):
        if type(config.get(key)) is not int or not 1 <= config[key] <= maximum:
            raise FeedError("INVALID_AGE_POLICY")
    limits = config.get("limits")
    if not isinstance(limits, dict) or not {"positive", "negative", "other", "social"} <= set(limits) or set(limits) - {"positive", "negative", "other", "social", "events", "background"}:
        raise FeedError("INVALID_SECTION_LIMITS")
    if any(type(n) is not int or not 1 <= n <= 100 for n in config["limits"].values()):
        raise FeedError("INVALID_SECTION_LIMITS")
    render = config.get("render", {})
    if not isinstance(render, dict) or set(render) - {"engine", "cards", "css_width", "scale"}:
        raise FeedError("INVALID_RENDER_CONFIGURATION")
    if render.get("engine", "auto") not in {"auto", "browser", "pillow"}:
        raise FeedError("INVALID_RENDER_ENGINE")
    if any(type(render[key]) is not int for key in render if key != "engine"):
        raise FeedError("INVALID_RENDER_CONFIGURATION")
    events_config = config.get("events", {})
    if not isinstance(events_config, dict) or set(events_config) - {"max_cards", "background_cards", "group_min_overlap", "group_corroborated_overlap", "group_strict_overlap", "group_max_hours", "history_days", "windows_minutes", "currency_hours", "fresh_rank_minutes", "direction_min_classified", "direction_min_share_pct", "rank_weights", "material_gate", "novelty_hours"}:
        raise FeedError("INVALID_EVENTS_CONFIGURATION")
    content_config = config.get("content", {})
    if not isinstance(content_config, dict) or set(content_config) - {"enabled", "max_stories", "timeout_seconds", "full_text_chars", "preview_chars"}:
        raise FeedError("INVALID_CONTENT_CONFIGURATION")
    if any(type(value) is not int or value < 1 for key, value in content_config.items() if key != "enabled"):
        raise FeedError("INVALID_CONTENT_CONFIGURATION")
    market_config = config.get("market_context", {})
    if not isinstance(market_config, dict) or set(market_config) - {"enabled", "provider", "assets"}:
        raise FeedError("INVALID_MARKET_CONTEXT_CONFIGURATION")
    return config


def safe_failure(error: Exception) -> str:
    if isinstance(error, FileNotFoundError):
        return "MISSING_INPUT_OR_CONFIGURATION"
    if isinstance(error, json.JSONDecodeError):
        return "MALFORMED_JSON"
    if isinstance(error, (FeedError, RuntimeError)) and re.fullmatch(r"[A-Z0-9_]+", str(error)):
        return str(error)
    return "LOCAL_" + type(error).__name__.upper()


def run_pipeline(root: Path, *, harvest: bool, send: bool = False, include_report: bool = False, feed_path: Path | None = None, as_of: datetime | None = None, briefing_path: Path | None = None) -> tuple[dict, int]:
    root = root.resolve()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid4().hex[:12]
    output_dir = root / "reports" / "runs" / run_id
    output_dir.mkdir(parents=True)
    manifest = {"schema_version": 1, "run_id": run_id, "mode": "INFORMATION_ONLY", "status": "STARTED", "output_dir": str(output_dir),
                "pages": [], "delivery": {"status": "NOT_REQUESTED"}, "started_at": iso(datetime.now(timezone.utc))}
    code = 1
    with run_lock(root / "state" / "run.lock"):
        write_json(root / "reports" / "manifest.json", manifest)
        try:
            config = load_config(root)
            feed = collect(root, config) if harvest else read_json(feed_path or root / "data" / "catalyst_feed.json")
            if briefing_path is not None:
                feed["briefing"] = read_json(briefing_path)
            validate_feed(feed)
            if "briefing" in feed and timestamp(feed["briefing"]["created_at"]) > datetime.now(timezone.utc):
                raise FeedError("FUTURE_BRIEFING_TIMESTAMP")
            assessment = as_of or datetime.now(timezone.utc)
            feed = assess_freshness(feed, assessment, config["max_feed_age_minutes"])
            if "events" not in feed:
                from .events import build
                history_path = root / "state" / "events.json"
                history = read_json(history_path) if history_path.exists() else {}
                feed["events"], history_block = build(feed, config, history, assessment)
                if harvest and not feed["is_fixture"]:
                    write_json(history_path, history_block)
            selected = sum(len(items) for items in select_alerts(feed, config["limits"]).values())
            feed["counts"].update(displayed_stories=selected, omitted_stories=len(feed["alerts"]) - selected)
            validate_feed(feed)
            write_json(output_dir / "input.json", feed)
            manifest.update(feed_id=feed["feed_id"], content_id=content_id(feed), input_status=feed["collection"]["status"],
                            coverage=feed["coverage"], freshness=feed["freshness"], is_fixture=feed["is_fixture"])
            from .render import render_feed
            rendered = render_feed(feed, output_dir, limits=config["limits"], regular_font=config.get("fonts", {}).get("regular"),
                                   bold_font=config.get("fonts", {}).get("bold"), render_options=config.get("render"))
            manifest.update(rendered, status="RENDERED", rendered_at=iso(datetime.now(timezone.utc)))
            manifest["report_sha256"] = hashlib.sha256(Path(manifest["report_path"]).read_bytes()).hexdigest()
            write_json(output_dir / "manifest.json", manifest)
            for page in manifest["pages"]:
                atomic_write(root / "reports" / Path(page["path"]).name, Path(page["path"]).read_bytes())
            atomic_write(root / "reports" / "catalyst_brief.md", Path(manifest["report_path"]).read_bytes())
            code = 0 if feed["collection"]["status"] == "OK" else 2
            if feed["freshness"]["state"] != "CURRENT":
                code = 2
            if send:
                from .telegram import publish
                env = load_env(root / ".env", dict(os.environ))
                manifest["delivery"] = publish(feed, manifest, root / "state", env, include_report=include_report)
                if manifest["delivery"]["status"] not in {"SENT", "SKIPPED_NO_CHANGE"}:
                    code = 3
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, ImportError) as error:
            manifest.update(status="FAILED", error=safe_failure(error), pages=[], delivery={"status": "NOT_ATTEMPTED"})
            code = 1
            if send:
                # A requested briefing that never renders must not fail silently in the owner's chat.
                try:
                    from .telegram import notify_failure
                    manifest["failure_notice"] = notify_failure(root / "state", load_env(root / ".env", dict(os.environ)), manifest["error"])
                except Exception as notice_error:
                    manifest["failure_notice"] = {"status": "NOT_SENT", "reason": safe_failure(notice_error)}
        finally:
            manifest["finished_at"] = iso(datetime.now(timezone.utc))
            write_json(output_dir / "manifest.json", manifest)
            write_json(root / "reports" / "manifest.json", manifest)
    return manifest, code


def setup_telegram(root: Path):
    if not sys.stdin.isatty():
        raise RuntimeError("INTERACTIVE_TERMINAL_REQUIRED")
    env_path = root / ".env"
    if env_path.is_symlink():
        raise RuntimeError("SYMLINK_ENV_REFUSED")
    current = load_env(env_path, {})
    if current.get("TELEGRAM_BOT_TOKEN"):
        raise RuntimeError("EXISTING_TOKEN_PRESENT_EDIT_ENV_LOCALLY")
    token = getpass.getpass("Owner-selected Telegram bot token (hidden): ").strip()
    chat = input("Owner numeric Telegram chat ID: ").strip()
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{20,}", token) or not re.fullmatch(r"-?[0-9]+", chat):
        raise RuntimeError("INVALID_TELEGRAM_CREDENTIAL_FORMAT")
    atomic_write(env_path, "TELEGRAM_BOT_TOKEN=" + token + "\nTELEGRAM_CHAT_ID=" + chat + "\nTELEGRAM_PUBLISH_ENABLED=false\n")
    os.chmod(env_path, 0o600)
    print("Credentials stored locally; publishing remains disabled. Run telegram-check, then enable TELEGRAM_PUBLISH_ENABLED in .env.")


def summary(manifest: dict):
    print(json.dumps({"run_id": manifest["run_id"], "status": manifest["status"], "input_status": manifest.get("input_status"),
                      "pages": len(manifest["pages"]), "displayed_stories": manifest.get("displayed_stories"), "omitted_stories": manifest.get("omitted_stories"),
                      "delivery": manifest["delivery"]["status"], "error": manifest.get("error"), "output_dir": manifest["output_dir"]}, indent=2))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Information-only Catalyst Radar; never accesses broker accounts or order tools.")
    parser.add_argument("--root", type=Path, default=ROOT, help="Explicit project root; defaults to the package's project")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "render"):
        command = commands.add_parser(name)
        command.add_argument("--send", action="store_true", help="Explicitly publish current-run output if configured and safe")
        command.add_argument("--include-report", action="store_true")
        if name == "render":
            command.add_argument("--feed", type=Path)
            command.add_argument("--briefing", type=Path, help="Explicit Qoder synthesis bound to this exact capture; never loaded automatically")
            command.add_argument("--as-of", help="Explicit ISO assessment time for reproducible rendering; publisher still checks the actual clock")
    for name in ("collect", "briefing-input", "validate", "doctor", "sources", "events", "telegram-check", "setup-telegram", "schedule"):
        commands.add_parser(name)
    commands.add_parser("promo", help="Promoter-channel pressure read from the current capture: what a shill channel pushes and its risk markers, never a token recommendation")
    commands.add_parser("metrics", help="Briefing-quality measurement: capture delay, duplicate rate, factual corrections, useful-alert rate")
    loop = commands.add_parser("loop", help="Bounded foreground loop, not an installed background schedule")
    loop.add_argument("--interval-minutes", type=int, default=30)
    loop.add_argument("--runs", type=int, default=48)
    loop.add_argument("--send", action="store_true")
    loop.add_argument("--include-report", action="store_true")
    notify = commands.add_parser("notify", help="One fixed-wording status alert for an owner-side check; never market content")
    notify.add_argument("--reason", required=True, help="Uppercase reason code such as WATCHDOG_NO_RUN_TODAY")
    ingest = commands.add_parser("ingest", help="Store owner-submitted text, a link or a PDF for the next collection; no mailbox integration")
    ingest.add_argument("--title", required=True, help="Short factual title for the submitted material")
    ingest.add_argument("--text", help="Pasted article or statement text")
    ingest.add_argument("--url", help="Submitted https article link; text is fetched at the next collection")
    ingest.add_argument("--pdf", type=Path, help="Local PDF to store; text extraction is unavailable in this runtime")
    ingest.add_argument("--publisher", help="Who published the material, when known")
    ingest.add_argument("--published", help="Known publication time as aware ISO; leave unset when unknown")
    watchdog = commands.add_parser("watchdog", help="Decide from a cloud-run evidence summary whether today's briefing arrived")
    watchdog.add_argument("--evidence", type=Path, required=True, help="JSON written by the owner-side automation turn; never fetched from the network")
    watchdog.add_argument("--no-alert", action="store_true", help="Archive and report without touching the messaging channel")
    watchdog.add_argument("--day-end", action="store_true", help="This is the day's final check, so alert on a distinct reason code")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    try:
        if args.command == "notify":
            from .telegram import notify_failure
            result = notify_failure(root / "state", load_env(root / ".env", dict(os.environ)), args.reason)
            print(json.dumps({"command": "notify", **result}, indent=2))
            return 0 if result["status"] in {"SENT", "SKIPPED_COOLDOWN"} else 3
        if args.command == "watchdog":
            from .watchdog import record
            path = args.evidence if args.evidence.is_absolute() else root / args.evidence
            result = record(root, read_json(path), datetime.now(timezone.utc), notify=not args.no_alert, day_end=args.day_end)
            print(json.dumps(result, indent=2))
            if result["verdict"] == "DELIVERED":
                return 0
            # A clean run whose receipt this environment cannot read is not a silent day: the
            # publishing run posts its own failure notice, so this stays a warning, not an alert.
            return 2 if result["verdict"] == "RUN_COMPLETED_UNVERIFIED" else 3
        if args.command == "ingest":
            from .ingest import submit
            result = submit(root, title=args.title, text=args.text, url=args.url, pdf=args.pdf,
                            publisher=args.publisher, published=args.published)
            print(json.dumps(result, indent=2))
            return 0
        if args.command in {"run", "render"}:
            path = getattr(args, "feed", None)
            if path and not path.is_absolute():
                path = root / path
            briefing_path = getattr(args, "briefing", None)
            if briefing_path and not briefing_path.is_absolute():
                briefing_path = root / briefing_path
            reference = timestamp(args.as_of) if getattr(args, "as_of", None) else None
            manifest, code = run_pipeline(root, harvest=args.command == "run", send=args.send, include_report=args.include_report, feed_path=path, as_of=reference, briefing_path=briefing_path)
            summary(manifest)
            return code
        if args.command == "collect":
            with run_lock(root / "state" / "run.lock"):
                feed = collect(root, load_config(root))
            print(json.dumps({"status": feed["collection"]["status"], "counts": feed["counts"]}, indent=2))
            return 0 if feed["collection"]["status"] == "OK" else 2
        if args.command == "briefing-input":
            from .briefing import packet
            feed = validate_feed(read_json(root / "data" / "catalyst_feed.json"))
            destination = root / "data" / "briefing_input.json"
            write_json(destination, packet(feed))
            print(json.dumps({"status": "EVIDENCE_READY", "path": str(destination), "stories": len(feed["alerts"]), "agent_synthesis": "NOT_YET_WRITTEN"}, indent=2))
        elif args.command == "validate":
            feed = validate_feed(read_json(root / "data" / "catalyst_feed.json"))
            print("VALIDATED " + feed["feed_id"])
        elif args.command == "sources":
            from .sources import registry
            status_path = root / "data" / "source_status.json"
            status = read_json(status_path) if status_path.exists() else None
            print(json.dumps(registry(root, status), indent=2))
        elif args.command == "events":
            block = validate_feed(read_json(root / "data" / "catalyst_feed.json")).get("events") or {}
            print(json.dumps({"reference": block.get("reference"), "summary_line": block.get("summary_line"),
                              "counts": block.get("counts"),
                              "events": [{"event_id": event.get("event_id"), "headline": event.get("headline"),
                                          "display_state": event.get("display_state"), "update_status": event.get("update_status"),
                                          "evidence_status": event.get("evidence_status"), "relationship": event.get("relationship"),
                                          "article_count": event.get("article_count"), "age_minutes": event.get("age_minutes"),
                                          "symbols": event.get("symbols"), "indirect_symbols": event.get("indirect_symbols"),
                                          "what_changed": event.get("what_changed")} for event in block.get("events", [])]}, indent=2))
        elif args.command == "promo":
            feed = validate_feed(read_json(root / "data" / "catalyst_feed.json"))
            blocks = feed.get("promoter_channels") or []
            if not blocks:
                print(json.dumps({"status": "NO_PROMOTER_CAPTURE",
                                  "note": "No promoter-channel post in this capture. Run collect; the registered "
                                          "promoter channels are read with the other sources."}, indent=2))
            for block in blocks:
                print(json.dumps({key: value for key, value in block.items() if key != "tokens"}, indent=2))
                for row in block.get("tokens") or []:
                    print("  %-12s %2s posts  cap %s  liq %s  holders %s  bundle %s%%  %s" % (
                        row["token"], row["posts"], row.get("claimed_market_cap") or "—",
                        row.get("claimed_liquidity") or "—", row.get("claimed_holders") or "—",
                        row.get("claimed_bundle_concentration_pct") if row.get("claimed_bundle_concentration_pct") is not None else "—",
                        row.get("security_flag") or "security not stated"))
                for note in block.get("notes") or []:
                    print("  note: " + note)
        elif args.command == "metrics":
            from .metrics import markdown, report
            data = report(read_json(root / "data" / "catalyst_feed.json"),
                          read_json(root / "state" / "events.json") if (root / "state" / "events.json").exists() else {},
                          read_json(root / "state" / "delivery.json") if (root / "state" / "delivery.json").exists() else {})
            print(json.dumps(data, indent=2))
            target = root / "reports" / "metrics.md"
            target.write_text(markdown(data), encoding="utf-8")
            print("Written: " + str(target))
        elif args.command == "doctor":
            from .web import browser_path
            config = load_config(root)
            env = load_env(root / ".env", dict(os.environ))
            browser = browser_path()
            print(json.dumps({"python": sys.version.split()[0], "pillow": importlib.metadata.version("Pillow"), "root": str(root),
                              "mode": config["mode"], "render_engine": config.get("render", {}).get("engine", "auto"),
                              "browser_binary": str(browser) if browser else None,
                              "telegram_configured": bool(env.get("TELEGRAM_BOT_TOKEN") and env.get("TELEGRAM_CHAT_ID")),
                              "publishing_enabled": env.get("TELEGRAM_PUBLISH_ENABLED", "false").lower() == "true",
                              "schedule_declared_in_config": bool(config.get("schedule", {}).get("enabled")),
                              "source_access": "Run collect to verify live source status."}, indent=2))
        elif args.command == "telegram-check":
            from .telegram import check_destination
            result = check_destination(load_env(root / ".env", dict(os.environ)))
            print(json.dumps(result, indent=2))
            return 0 if result["status"] == "VERIFIED_READ_ONLY" else 3
        elif args.command == "setup-telegram":
            setup_telegram(root)
        elif args.command == "schedule":
            config = load_config(root)
            declared = bool(config["schedule"].get("enabled"))
            print(json.dumps({"status": "DECLARED_ACTIVE_IN_CLOUD" if declared else "NOT_INSTALLED",
                              "declared_by": "config.json; this process installs no scheduler, so read the cloud deployment for live state",
                              "requested_schedule": config["schedule"],
                              "planned_source_fetches_per_day": len(config["source_ids"]) * config["schedule"]["max_runs_per_day"],
                              "note": "A cloud deployment owns the timer, not this repository. Missing local state/delivery.json does not prove a cloud run failed: cloud delivery state is not durable, so verify against the intended Telegram chat. Qoder synthesis consumes credits; Python does not call a model. Local loop is not a cloud substitute."}, indent=2))
        elif args.command == "loop":
            if not 5 <= args.interval_minutes <= 1440 or not 1 <= args.runs <= 48:
                raise FeedError("LOOP_REQUIRES_5_TO_1440_MINUTES_AND_1_TO_48_RUNS")
            code = 0
            for index in range(args.runs):
                manifest, code = run_pipeline(root, harvest=True, send=args.send, include_report=args.include_report)
                summary(manifest)
                if code == 1 or (args.send and manifest["delivery"]["status"] not in {"SENT", "SKIPPED_NO_CHANGE"}):
                    return code
                if index + 1 < args.runs:
                    time.sleep(args.interval_minutes * 60)
            return code
        return 0
    except KeyboardInterrupt:
        print("STOPPED_BY_OWNER")
        return 130
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, ImportError) as error:
        print(json.dumps({"status": "FAILED", "reason": safe_failure(error)}))
        return 1
