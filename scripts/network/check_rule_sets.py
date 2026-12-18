#!/usr/bin/env python3
"""Verify availability and native compilation of all remote rule sets in purposes.toml."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import tomllib
from urllib.parse import urlsplit

import domain_policy


SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CATALOG = SCRIPT_DIR.parents[1] / "data/network/purposes.toml"

SHADOWROCKET_RULE_KINDS = {
    "AND",
    "DEST-PORT",
    "DOMAIN",
    "DOMAIN-KEYWORD",
    "DOMAIN-SET",
    "DOMAIN-SUFFIX",
    "DOMAIN-WILDCARD",
    "DST-PORT",
    "GEOIP",
    "IN-PORT",
    "IP-ASN",
    "IP-CIDR",
    "IP-CIDR6",
    "NOT",
    "OR",
    "PROCESS-NAME",
    "PROTOCOL",
    "SRC-IP",
    "URL-REGEX",
    "USER-AGENT",
}


JSDELIVR_GH_RE = re.compile(
    r"^https?://(?:cdn|fastly|gcore|testingcf)\.jsdelivr\.net/gh/([^/@]+)/([^/@]+)(?:@([^/]+))?/(.+)$"
)
FAIL_FAST_HTTP_ERRORS = {"404", "410"}


class IncompatibleRuleSet(ValueError):
    """A downloaded rule set was rejected by a client or its rule schema."""


def check_transfer(returncode):
    # DNS, connect, partial transfer, HTTP failure, request timeout and transport errors.
    if returncode not in {0, 6, 7, 18, 22, 28, 52, 55, 56, 92}:
        raise RuntimeError(f"Unexpected curl exit code {returncode}")


def resolve_check_url(url):
    match = JSDELIVR_GH_RE.match(url)
    if not match:
        return url
    owner, repo, ref, path = match.groups()
    return f"https://raw.githubusercontent.com/{owner}/{repo}/{ref or 'HEAD'}/{path}"


def referenced_tags(rule):
    tags = set(rule.get("rule_set", []))
    for child in rule.get("rules", []):
        tags |= referenced_tags(child)
    return tags


def collect_targets(catalog):
    scopes_by_tag = {tag: set() for tag in catalog.get("rule_sets", {})}
    for rule in catalog.get("rules", []):
        scope = rule["scope"]
        for tag in referenced_tags(rule):
            if tag not in scopes_by_tag:
                raise ValueError(f"rule references unknown rule_set tag: {tag}")
            scopes_by_tag[tag].add(scope)

    defaults = catalog.get("rule_set_defaults", {})
    targets = []
    for tag, definition in catalog.get("rule_sets", {}).items():
        scopes = sorted(scopes_by_tag[tag]) or ["domain"]
        url = definition.get("url")
        if url is not None:
            parsed = urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError(f"{tag}: invalid sing-box rule_set URL: {url}")
            fmt = definition.get("format", defaults.get("format", "binary"))
            if fmt not in {"source", "binary"}:
                raise ValueError(f"unsupported sing-box rule_set format: {fmt}")
            targets.append(
                {
                    "tag": tag,
                    "client": "sing-box",
                    "url": resolve_check_url(url),
                    "format": fmt,
                    "scopes": scopes,
                }
            )
        for item in definition.get("shadowrocket", []):
            kind, sep, rest = item.partition(",")
            if kind == "RULE-SET" and sep:
                sr_url = rest.split(",", 1)[0].strip()
                parsed = urlsplit(sr_url)
                if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                    raise ValueError(f"{tag}: invalid Shadowrocket RULE-SET URL: {sr_url}")
                targets.append(
                    {
                        "tag": tag,
                        "client": "shadowrocket",
                        "url": resolve_check_url(sr_url),
                        "format": "shadowrocket",
                        "scopes": scopes,
                    }
                )
    return targets


def probe_single(url, output, *, curl, timeout, retry_delays=(2.0, 5.0, 10.0)):
    last_error = "request failed"
    for delay in (0.0, *retry_delays):
        if delay > 0:
            time.sleep(delay)
        output.unlink(missing_ok=True)
        result = subprocess.run(
            [
                curl,
                "--http2",
                "--location",
                "--silent",
                "--show-error",
                "--connect-timeout",
                "15",
                "--max-time",
                str(timeout),
                "--max-filesize",
                "33554432",
                "--proto",
                "=http,https",
                "--proto-redir",
                "=http,https",
                "--output",
                str(output),
                "--write-out",
                "%{http_code}",
                url,
            ],
            capture_output=True,
            text=True,
            timeout=timeout + 15,
        )
        check_transfer(result.returncode)
        code = result.stdout.strip()
        if not re.fullmatch(r"[0-9]{3}", code):
            raise RuntimeError("curl did not return a valid HTTP status")
        if result.returncode == 0 and code == "200":
            if output.stat().st_size > 0:
                return None
            last_error = "empty response body"
            continue
        if code in FAIL_FAST_HTTP_ERRORS:
            output.unlink(missing_ok=True)
            return f"HTTP {code}"
        if result.returncode != 0:
            detail = result.stderr.strip() or f"curl exit {result.returncode}"
            last_error = f"{detail} (HTTP {code})" if code and code != "000" else detail
        else:
            last_error = f"HTTP {code}"
    output.unlink(missing_ok=True)
    return last_error


def fetch_all(urls, stage, *, curl="curl", parallel_max=4, timeout=60, retry_delays=(2.0, 5.0, 10.0)):
    unique = list(dict.fromkeys(urls))
    if not unique:
        return {}, {}
    paths = {url: stage / f"payload-{index}" for index, url in enumerate(unique)}
    config_lines = []
    for url, path in paths.items():
        escaped_url = url.replace("\\", "\\\\").replace('"', '\\"')
        escaped_out = str(path).replace("\\", "\\\\").replace('"', '\\"')
        config_lines.append(f'url = "{escaped_url}"\noutput = "{escaped_out}"\n')
    config_path = stage / "curl-batch.cfg"
    config_path.write_text("".join(config_lines))

    batch = subprocess.run(
        [
            curl,
            "--http2",
            "--parallel",
            "--parallel-max",
            str(parallel_max),
            "--fail",
            "--remove-on-error",
            "--write-out",
            "%{urlnum} %{exitcode}\n",
            "--location",
            "--silent",
            "--show-error",
            "--connect-timeout",
            "15",
            "--max-time",
            str(timeout),
            "--retry",
            "2",
            "--retry-delay",
            "1",
            "--max-filesize",
            "33554432",
            "--proto",
            "=http,https",
            "--proto-redir",
            "=http,https",
            "--config",
            str(config_path),
        ],
        capture_output=True,
        text=True,
        timeout=max(180, timeout * 4),
    )
    check_transfer(batch.returncode)
    # Parallel transfers can finish in any order, with different exit codes.
    transfers = {}
    for line in batch.stdout.splitlines():
        index, status = map(int, line.split())
        check_transfer(status)
        if index in transfers:
            raise RuntimeError("Duplicate curl transfer result")
        transfers[index] = status
    if transfers.keys() != set(range(len(paths))):
        raise RuntimeError("Incomplete curl transfer results")

    errors = {}
    for index, (url, path) in enumerate(paths.items()):
        if transfers[index] or path.stat().st_size == 0:
            error = probe_single(
                url,
                path,
                curl=curl,
                timeout=timeout,
                retry_delays=retry_delays,
            )
            if error is not None:
                errors[url] = error
    return paths, errors


def collect_patterns(rule):
    patterns = list(rule.get("domain_regex", []))
    patterns.extend(re.escape(word) for word in rule.get("domain_keyword", []))
    for child in rule.get("rules", []):
        patterns.extend(collect_patterns(child))
    return patterns


def run_sing_box(sing_box, operation, payload):
    proc = subprocess.run(
        [sing_box, "rule-set", operation, "stdin", "--output", "/dev/stdout"],
        input=payload,
        capture_output=True,
        timeout=120,
    )
    if proc.returncode == 1:
        detail = proc.stderr.decode(errors="replace").strip() or "exit 1"
        raise IncompatibleRuleSet(f"sing-box rule-set {operation} failed: {detail}")
    proc.check_returncode()
    if not proc.stdout:
        raise RuntimeError("sing-box produced an empty rule set")
    return proc.stdout


def validate_sing_box(target, payload, *, sing_box):
    tag = target["tag"]
    fmt = target["format"]
    if fmt == "binary":
        document = json.loads(run_sing_box(sing_box, "decompile", payload))
    elif fmt == "source":
        try:
            document = json.loads(payload.decode())
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise IncompatibleRuleSet(f"invalid JSON source rule_set: {error}") from error
        run_sing_box(sing_box, "compile", payload)
    else:
        raise ValueError(f"unsupported sing-box rule_set format: {fmt}")

    if not isinstance(document, dict) or document.get("version") not in {1, 2, 3, 4}:
        raise IncompatibleRuleSet(f"unsupported rule_set version: {document.get('version') if isinstance(document, dict) else type(document).__name__}")
    rules = document.get("rules")
    if not isinstance(rules, list) or not rules:
        raise IncompatibleRuleSet("rule_set contains no rules")

    patterns = []
    if "domain" in target["scopes"]:
        for index, rule in enumerate(rules):
            try:
                normalized = domain_policy.condition(rule, f"{tag}/rules/{index}", {}, headless=True)
            except ValueError as error:
                raise IncompatibleRuleSet(str(error)) from error
            patterns.extend(collect_patterns(normalized))
    return patterns


def validate_shadowrocket(target, path):
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as error:
        raise IncompatibleRuleSet(f"invalid UTF-8 rule list: {error}") from error
    sample = text.lstrip()[:64].lower()
    if sample.startswith(("<!doctype", "<html")):
        raise IncompatibleRuleSet("received HTML document instead of Shadowrocket rule list")

    count = 0
    for line_no, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith(("#", "//", ";")):
            continue
        kind, sep, rest = line.partition(",")
        kind = kind.strip()
        if not sep or not rest.strip():
            raise IncompatibleRuleSet(f"line {line_no}: malformed rule entry: {line[:80]}")
        if kind not in SHADOWROCKET_RULE_KINDS:
            raise IncompatibleRuleSet(f"line {line_no}: unsupported Shadowrocket rule type {kind!r}")
        count += 1
    if count == 0:
        raise IncompatibleRuleSet("Shadowrocket rule list contains no active rules")


def check_catalog(
    catalog,
    *,
    curl="curl",
    sing_box="sing-box",
    regex_tool="route-regex",
    parallel_max=4,
    timeout=60,
    retry_delays=(2.0, 5.0, 10.0),
):
    if isinstance(catalog, Path):
        catalog = tomllib.loads(catalog.read_text())
    targets = collect_targets(catalog)
    failures = []
    with tempfile.TemporaryDirectory(prefix="check-rulesets-") as temporary:
        stage = Path(temporary)
        paths, fetch_errors = fetch_all(
            [target["url"] for target in targets],
            stage,
            curl=curl,
            parallel_max=parallel_max,
            timeout=timeout,
            retry_delays=retry_delays,
        )
        validated_cache = {}
        pattern_owners = {}
        for target in targets:
            url = target["url"]
            if url in fetch_errors:
                failures.append(
                    {
                        "tag": target["tag"],
                        "client": target["client"],
                        "url": url,
                        "kind": "download",
                        "error": fetch_errors[url],
                    }
                )
                continue
            cache_key = (target["client"], target["format"], tuple(target["scopes"]), url)
            if cache_key in validated_cache:
                cached_error, cached_patterns = validated_cache[cache_key]
            else:
                cached_error, cached_patterns = None, []
                try:
                    if target["client"] == "sing-box":
                        cached_patterns = validate_sing_box(target, paths[url].read_bytes(), sing_box=sing_box)
                    else:
                        validate_shadowrocket(target, paths[url])
                except IncompatibleRuleSet as error:
                    cached_error = str(error)
                validated_cache[cache_key] = (cached_error, cached_patterns)

            if cached_error is not None:
                failures.append(
                    {
                        "tag": target["tag"],
                        "client": target["client"],
                        "url": url,
                        "kind": "compatibility",
                        "error": cached_error,
                    }
                )
            else:
                for pattern in cached_patterns:
                    pattern_owners.setdefault(pattern, (target["tag"], url))

        if pattern_owners and regex_tool:
            expressions = sorted(pattern_owners)
            checked = subprocess.run(
                [regex_tool],
                input=json.dumps(expressions),
                text=True,
                capture_output=True,
                timeout=30,
            )
            if checked.returncode == 1:
                failures.append(
                    {
                        "tag": "domain_regex",
                        "client": "sing-box",
                        "url": "",
                        "kind": "compatibility",
                        "error": "route-regex validation failed: " + checked.stderr.strip(),
                    }
                )
            else:
                checked.check_returncode()

    unique_urls = len(dict.fromkeys(target["url"] for target in targets))
    return {
        "checked_targets": len(targets),
        "unique_urls": unique_urls,
        "failures": failures,
    }


def write_step_summary(result):
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    lines = ["### Remote Rule-Set Verification\n"]
    if not result["failures"]:
        lines.append(
            f"- Passed: **{result['checked_targets']}** rule-set references "
            f"(**{result['unique_urls']}** unique URLs).\n"
        )
    else:
        lines.append(
            f"- Failed: **{len(result['failures'])}** of {result['checked_targets']} references.\n\n"
            "| Tag | Client | URL | Error |\n"
            "| --- | --- | --- | --- |\n"
        )
        for item in result["failures"]:
            error = item["error"].replace("|", "\\|").replace("\n", " ")
            lines.append(f"| `{item['tag']}` | `{item['client']}` | `{item['url']}` | {error} |\n")
    with Path(summary_path).open("a", encoding="utf-8") as handle:
        handle.write("".join(lines))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG)
    parser.add_argument("--curl", default="curl")
    parser.add_argument("--sing-box", default="sing-box")
    parser.add_argument("--regex-tool", default="route-regex")
    parser.add_argument("--parallel-max", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=60)
    args = parser.parse_args()

    result = check_catalog(
        args.catalog,
        curl=args.curl,
        sing_box=args.sing_box,
        regex_tool=args.regex_tool,
        parallel_max=args.parallel_max,
        timeout=args.timeout,
    )
    write_step_summary(result)
    if result["failures"]:
        for item in result["failures"]:
            print(
                f"FAIL [{item['tag']}] ({item['client']}) {item['url']}: {item['error']}",
                file=sys.stderr,
            )
        return 1
    print(
        json.dumps(
            {
                "result": "passed",
                "checkedTargets": result["checked_targets"],
                "uniqueUrls": result["unique_urls"],
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
