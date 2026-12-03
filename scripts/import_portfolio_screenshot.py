#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Import holdings from a broker position screenshot (e.g. Eastmoney App).

The broker apps expose no public API for a personal holding list, so this
script reads a screenshot with the configured vision model and writes the
parsed rows as opening buy trades in the local portfolio ledger.

Preview is the default; pass ``--apply`` to write. Repeat imports replace the
trades created by the previous import, so they converge instead of stacking.

Usage:
    python scripts/import_portfolio_screenshot.py shot.png
    python scripts/import_portfolio_screenshot.py shot.png --apply
    python scripts/import_portfolio_screenshot.py a.png b.png --apply --as-of 2026-12-01
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

_MIME_BY_SUFFIX = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="从持仓截图识别持仓并写入本地持仓台账（默认只预览）",
    )
    parser.add_argument("images", nargs="+", help="持仓截图路径，可传多张")
    parser.add_argument("--account-id", type=int, default=None, help="写入的账户 ID；默认使用第一个可用账户")
    parser.add_argument("--as-of", default=None, help="建仓日期 YYYY-MM-DD，默认今天")
    parser.add_argument("--apply", action="store_true", help="确认写入；不加此参数只预览")
    parser.add_argument(
        "--keep-existing",
        action="store_true",
        help="保留上次截图导入的交易（默认替换，避免持仓被重复累加）",
    )
    return parser.parse_args()


def _read_image(path: Path) -> tuple[bytes, str]:
    mime_type = _MIME_BY_SUFFIX.get(path.suffix.lower())
    if not mime_type:
        raise SystemExit(f"不支持的图片后缀: {path.suffix}（支持 jpg/jpeg/png/webp/gif）")
    if not path.is_file():
        raise SystemExit(f"文件不存在: {path}")
    return path.read_bytes(), mime_type


def _print_preview(rows: list[dict]) -> None:
    print(f"\n识别到 {len(rows)} 条持仓：")
    print(f"  {'代码':<10} {'名称':<12} {'数量':>12} {'成本价':>10}")
    print("  " + "-" * 50)
    for row in rows:
        name = row.get("name") or "-"
        print(f"  {row['symbol']:<10} {name:<12} {row['quantity']:>12,.0f} {row['cost_price']:>10,.2f}")


def main() -> int:
    args = _parse_args()

    from src.services.portfolio_position_import import (
        PositionImportError,
        extract_positions_from_image,
        import_positions,
    )
    from src.services.portfolio_service import PortfolioService

    positions: list[dict] = []
    for raw_path in args.images:
        path = Path(raw_path).expanduser()
        image_bytes, mime_type = _read_image(path)
        print(f"正在识别: {path}")
        try:
            rows = extract_positions_from_image(image_bytes, mime_type)
        except (ValueError, PositionImportError) as exc:
            raise SystemExit(f"识别失败（{path.name}）: {exc}") from exc
        if not rows:
            print(f"  未识别到持仓: {path.name}")
        positions.extend(rows)

    if not positions:
        print("\n没有可写入的持仓。请确认截图是持仓列表页，且包含数量与成本价。")
        return 1

    _print_preview(positions)

    if not args.apply:
        print("\n预览模式，未写入。确认无误后加 --apply 写入，例如：")
        print(f"  python scripts/import_portfolio_screenshot.py {' '.join(args.images)} --apply")
        return 0

    trade_date = date.fromisoformat(args.as_of) if args.as_of else None
    summary = import_positions(
        PortfolioService(),
        positions,
        account_id=args.account_id,
        trade_date=trade_date,
        replace=not args.keep_existing,
    )

    print("\n写入结果：")
    print(f"  账户: {summary['account_id']}" + ("（已自动创建「东方财富」账户）" if summary["created_account"] else ""))
    print(f"  建仓日期: {summary['trade_date']}")
    print(f"  替换旧截图交易: {summary['replaced']}")
    print(f"  写入成功: {len(summary['imported'])}")
    if summary["skipped"]:
        print(f"  跳过: {len(summary['skipped'])}")
        for item in summary["skipped"]:
            print(f"    - {item['symbol']}: {item['reason']}")

    print("\n下一步：让每日分析带上这些持仓")
    print("  python main.py --with-portfolio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
