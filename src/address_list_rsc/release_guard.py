"""Check a fresh build against the last published RouterOS address lists."""

from argparse import ArgumentParser
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from html import escape
from ipaddress import IPv4Address, ip_address, ip_network
import json
import os
from pathlib import Path
import re

from src.address_list_rsc.isp import RULE_DICT as ISP_V4
from src.address_list_rsc.ispv6 import RULE_DICT as ISP_V6
from src.address_list_rsc.regions import PROVINCES

# Relative to the same list in the last published snapshot. Compare address
# unions rather than line counts; merging CIDRs (or duplicating one) is harmless.
MAX_LOSS = 10  # percent of previously covered addresses
MAX_GROWTH = 25  # guard against an unexpectedly broad allowlist
EXPECTED = {
    "isp.rsc": dict.fromkeys((*ISP_V4, "exist_line"), 4),
    "ispv6.rsc": dict.fromkeys(ISP_V6, 6),
    "china.rsc": {"all_cn_cidr": 4},
    "cloudflare.rsc": {"cloudflare_ipv4": 4, "cloudflare_ipv6": 6},
    **{f"regions/region_{slug}.rsc": {f"region_{name}": 4}
       for _, slug, name in PROVINCES},
}

HEADER = re.compile(r'/log info "Loading (\w+)(?: ipv([46]))? address list"')
ENTRY = re.compile(r':do \{ add address=(\S+) list=(\w+)(?: comment="[^"\\$\x00-\x1f]*")? \} on-error=\{\}')


@dataclass
class ListStats:
    rows: int
    intervals: list[tuple[int, int]]

    @property
    def coverage(self):
        return sum(end - start + 1 for start, end in self.intervals)


def address_range(value, version):
    if "%" in value:
        raise ValueError("scoped address")
    if "-" in value and version == 4:
        first, last = value.split("-", 1)
        start, end = int(IPv4Address(first)), int(IPv4Address(last))
    elif "/" in value:
        network = ip_network(value, strict=True)
        if network.version != version:
            raise ValueError(f"expected IPv{version}")
        start, end = int(network.network_address), int(network.broadcast_address)
    else:
        address = ip_address(value)
        if address.version != version:
            raise ValueError(f"expected unscoped IPv{version}")
        start = end = int(address)
    if start > end:
        raise ValueError("reversed address range")
    return start, end


def union(ranges):
    result = []
    for start, end in sorted(ranges):
        if result and start <= result[-1][1] + 1:
            old_start, old_end = result[-1]
            result[-1] = (old_start, max(old_end, end))
        else:
            result.append((start, end))
    return result


def intersection_size(left, right):
    i = j = total = 0
    while i < len(left) and j < len(right):
        a, b = left[i]
        c, d = right[j]
        total += max(0, min(b, d) - max(a, c) + 1)
        if b < d:
            i += 1
        else:
            j += 1
    return total


def inspect_file(path, expected):
    ranges = defaultdict(list)
    active = None
    prefix = []
    if path.is_symlink() or not path.is_file():
        raise ValueError("missing or not a regular file")
    with path.open(encoding="utf-8") as file:
        for number, line in enumerate(file, 1):
            line = line.rstrip("\r\n")
            if not line:
                continue
            if prefix:
                if line == prefix[0]:
                    prefix.pop(0)
                    continue
                raise ValueError(f"line {number}: missing or mismatched address-list header")
            header = HEADER.fullmatch(line)
            if header:
                active = header[1]
                # The Cloudflare generator historically leaves the family out of its log line.
                version = int(header[2]) if header[2] else {
                    "cloudflare_ipv4": 4, "cloudflare_ipv6": 6
                }.get(active)
                if active in ranges or active not in expected or expected[active] != version:
                    raise ValueError(f"line {number}: unexpected, duplicate or wrong-family list {active}")
                ranges[active] = []
                command = "/ip" if version == 4 else "/ipv6"
                command += " firewall address-list"
                prefix = [f"{command} remove [{command} find list={active}]", command]
                continue
            entry = ENTRY.fullmatch(line)
            if not entry or active is None or entry[2] != active:
                raise ValueError(f"line {number}: unexpected address-list command")
            try:
                ranges[active].append(address_range(entry[1], expected[active]))
            except ValueError as error:
                raise ValueError(f"line {number}: malformed IPv{expected[active]} address") from error
    if prefix:
        raise ValueError("incomplete address-list header")
    missing = [name for name in expected if not ranges.get(name)]
    if missing:
        raise ValueError("missing or empty lists: " + ", ".join(missing))
    return {name: ListStats(len(rows), union(rows)) for name, rows in ranges.items()}


def compare(baseline, candidate):
    checks = []
    problems = []
    for label, output in (("baseline", baseline), ("candidate", candidate)):
        extras = sorted(path.relative_to(output).as_posix()
                        for path in output.rglob("*.rsc")
                        if path.relative_to(output).as_posix() not in EXPECTED)
        if extras:
            problems.append(f"{label}: unexpected files: " + ", ".join(extras))
    for relative, expected in EXPECTED.items():
        stats = {}
        for label, output in (("baseline", baseline), ("candidate", candidate)):
            try:
                stats[label] = inspect_file(output / relative, expected)
            except (OSError, ValueError) as error:
                problems.append(f"{label} {relative}: {error}")
        for name in expected:
            before = stats.get("baseline", {}).get(name)
            after = stats.get("candidate", {}).get(name)
            row = dict(file=relative, name=name, before_rows=before.rows if before else None,
                       after_rows=after.rows if after else None,
                       before_coverage=before.coverage if before else None,
                       after_coverage=after.coverage if after else None,
                       lost=None, added=None)
            checks.append(row)
            if not before or not after:
                continue
            shared = intersection_size(before.intervals, after.intervals)
            lost = before.coverage - shared
            added = after.coverage - shared
            row.update(lost=lost, added=added)
            # Check actual loss even if it is disguised by gains elsewhere.
            if lost * 100 > before.coverage * MAX_LOSS:
                problems.append(f"{relative} / {name}: lost over {MAX_LOSS}% of previous address coverage")
            if added * 100 > before.coverage * MAX_GROWTH:
                problems.append(f"{relative} / {name}: added over {MAX_GROWTH}% of previous address coverage")
    return {"lists": checks, "problems": problems}


def pct(part, whole):
    return "—" if part is None or not whole else f"{Decimal(part) * 100 / Decimal(whole):.3f}%"


def number(value):
    return "—" if value is None else str(value)


def summary(report, base_sha, build, validation, publish, sources):
    lines = [
        "## RouterOS 地址列表构建",
        f"- 生成：`{build}` ｜ 校验：`{validation}` ｜ 发布：`{publish}`",
        f"- 覆盖率门限：旧地址空间丢失 > {MAX_LOSS}%，或新增地址空间 > {MAX_GROWTH}%，停止发布。",
    ]
    repo = os.environ.get("GITHUB_REPOSITORY")
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    if re.fullmatch(r"[0-9a-f]{40}", base_sha) and repo:
        lines.append(f"- [比较基线（上次提交的产物）]({server}/{repo}/tree/{base_sha}/output)")
    if publish == "failure":
        lines.append("- 发布步骤失败，请查看日志；未强制覆盖远端。")
    elif validation != "success":
        lines.append("- 未通过生成或校验，本次没有发布产物。")
    elif publish == "skipped":
        lines.append("- 非 main 分支只验证，不提交、不推送。")

    if report:
        for error in report["problems"]:
            lines.append("  - " + escape(str(error).replace("\n", " ")).replace("`", "&#96;").replace("[", "&#91;"))
        lines += [
            "", "| 名单 | 条数（旧 → 新） | 地址覆盖数（旧 → 新） | 丢失旧覆盖 | 新增覆盖 |",
            "|---|---:|---:|---:|---:|",
        ]
        for row in report["lists"]:
            before = row["before_coverage"]
            lines.append(
                f'| `{row["name"]}` | {number(row["before_rows"])} → {number(row["after_rows"])} | '
                f'{number(before)} → {number(row["after_coverage"])} | '
                f'{pct(row["lost"], before)} | {pct(row["added"], before)} |'
            )
    lines += ["", "### 本次取得的上游数据"]
    if not sources:
        lines.append("没有可用的下载记录。")
    for source in sources:
        version = f'，版本 `{source["version"]}`' if source.get("version") else ""
        lines.append(f'- `{source["source"]}`{version}：{source["size"]} B，SHA-256 `{source["sha256"]}`')
    return "\n".join(lines) + "\n"


def main():
    parser = ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    validate = sub.add_parser("validate")
    validate.add_argument("--baseline", type=Path, required=True)
    validate.add_argument("--candidate", type=Path, required=True)
    validate.add_argument("--report", type=Path, required=True)

    render = sub.add_parser("summary")
    render.add_argument("--report", type=Path, required=True)
    render.add_argument("--sources", type=Path, required=True)
    render.add_argument("--base-sha", default="")
    render.add_argument("--build", required=True)
    render.add_argument("--validation", required=True)
    render.add_argument("--publish", required=True)
    args = parser.parse_args()
    if args.command == "validate":
        report = compare(args.baseline, args.candidate)
        args.report.write_text(json.dumps(report, ensure_ascii=False) + "\n", encoding="utf-8")
        for issue in report["problems"]:
            print(issue)
        print(f'Checked {len(report["lists"])} address lists in {len(EXPECTED)} files.')
        return bool(report["problems"])

    report = json.loads(args.report.read_text()) if args.report.is_file() else None
    sources = ([json.loads(line) for line in args.sources.read_text().splitlines()]
               if args.sources.is_file() else [])
    print(summary(report, args.base_sha, args.build, args.validation, args.publish, sources), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
