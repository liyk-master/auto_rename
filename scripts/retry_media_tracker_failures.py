#!/usr/bin/env python
"""
Media Tracker 失败条目手动补投脚本

用途：
  网盘上传成功后会推送 Media Tracker，但当 Media Tracker 连接 TMDB 不顺畅时
  推送会失败。系统在重试全部用尽后，会把失败条目导出到 JSON 清单
  （默认 data/media_tracker_failed.json），本脚本读取该清单并重新补投。

补投逻辑复用 MediaTrackerUploader.upload()：
  - 自带重试（读取 [media_tracker] 配置：4xx 不重试，5xx/超时/业务失败码重试）
  - 补投成功后会从清单自动移除该条目（即使 upload_export_failures = False）
  - 仍失败则更新清单中的失败信息（error / failed_at）

注：清单路径来自 `[media_tracker] upload_failed_export_path`，相对路径锁在**项目根**
（见 resolve_runtime_path），与服务写入的是同一份文件，不随当前目录变化。

用法：
  python scripts/retry_media_tracker_failures.py                # 全部补投
  python scripts/retry_media_tracker_failures.py --dry-run      # 只列出，不补投
  python scripts/retry_media_tracker_failures.py --config X.ini # 指定配置文件
  python scripts/retry_media_tracker_failures.py --list-file Y  # 指定清单文件
"""

import argparse
import logging
import sys
from pathlib import Path

# 让脚本能找到 src 包
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from video_organizer.core.config_loader import load_config  # noqa: E402
from video_organizer.upload.media_tracker_uploader import (  # noqa: E402
    MediaTrackerUploader,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="补投 Media Tracker 失败条目")
    parser.add_argument("--config", help="config.ini 路径（默认自动查找）")
    parser.add_argument(
        "--list-file", help="失败清单 JSON 路径（默认读 [media_tracker] 配置）"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="只列出待补投条目，不实际补投"
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="详细日志")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    config = load_config(args.config)
    mt_config = dict(config.get("media_tracker", {}))

    # 构造上传器。补投是手动触发的独立操作，即使 upload_enabled=False 也照常进行。
    uploader = MediaTrackerUploader(mt_config)
    uploader.enabled = True
    if not uploader.token:
        print("❌ [media_tracker] 未配置 token，无法补投。请检查 config.ini。")
        return 2

    if args.list_file:
        uploader.failed_export_path = Path(args.list_file).expanduser().resolve()

    list_path = uploader.failed_export_path
    if not list_path.exists():
        print(f"✅ 失败清单不存在，无需补投: {list_path}")
        return 0

    records = uploader._load_failed_records()
    if not records:
        print(f"✅ 失败清单为空，无需补投: {list_path}")
        return 0

    print(f"📋 待补投条目 {len(records)} 条，清单: {list_path}\n")
    for i, rec in enumerate(records, 1):
        print(
            f"  [{i}] {rec.get('name')}  (sha256={str(rec.get('sha256'))[:12]}..., "
            f"上次失败: {rec.get('error', '未知')}, 时间: {rec.get('failed_at', '-')})"
        )

    if args.dry_run:
        print("\n（dry-run，未实际补投）")
        return 0

    print("\n🚀 开始补投...\n")
    ok_count = 0
    # 复制一份，避免迭代过程中被成功补投的条目从清单移除导致跳项
    for rec in list(records):
        name = rec.get("name", "")
        sha256 = rec.get("sha256", "")
        size = rec.get("size", 0)
        cloud = rec.get("cloud")
        success = uploader.upload(sha256=sha256, size=size, name=name, cloud=cloud)
        status = "✓ 成功" if success else "✗ 仍失败"
        print(f"  {status}: {name}")
        if success:
            ok_count += 1

    remaining = len(uploader._load_failed_records())
    print(f"\n补投完成：成功 {ok_count}/{len(records)}，清单剩余 {remaining} 条。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
