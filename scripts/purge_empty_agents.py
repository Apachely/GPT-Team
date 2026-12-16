"""清理「零痕迹」代理账号：无订单、无钱包流水、无佣金、余额为 0、无下级。

仅对满足全部安全条件的代理执行「永久删除」（与后台的永久删除语义一致）。
默认是 dry-run，必须显式传入 --apply 才真正删除。

用法：
    python scripts/purge_empty_agents.py            # 预览
    python scripts/purge_empty_agents.py --apply    # 执行
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

CANDIDATE_SQL = """
SELECT a.id, a.username, a.email, a.status
FROM accounts a
WHERE a.role = 'agent'
  -- 只清理"已开户"的正式代理。绝不动 pending（待审核）和任何申请人：
  -- 待审核账号本就零流水，误删会留下无法审核的孤儿申请。
  AND a.status = 'active'
  AND NOT EXISTS (SELECT 1 FROM agent_applications ap WHERE ap.account_id = a.id)
  AND COALESCE((SELECT w.balance FROM agent_wallets w WHERE w.agent_id = a.id), 0) = 0
  AND COALESCE((SELECT w.frozen_amount FROM agent_wallets w WHERE w.agent_id = a.id), 0) = 0
  AND COALESCE(a.total_recharge_amount, 0) = 0
  AND COALESCE(a.total_consumption_amount, 0) = 0
  AND NOT EXISTS (SELECT 1 FROM agent_orders o WHERE o.agent_id = a.id)
  AND NOT EXISTS (SELECT 1 FROM wallet_ledgers l WHERE l.agent_id = a.id)
  AND NOT EXISTS (SELECT 1 FROM agent_commission_ledgers c WHERE c.from_agent_id = a.id OR c.to_agent_id = a.id)
  AND NOT EXISTS (SELECT 1 FROM agent_code_allocations al WHERE al.agent_id = a.id)
  AND NOT EXISTS (SELECT 1 FROM agent_cdks k WHERE k.generated_by_agent_id = a.id OR k.redeemed_account_id = CAST(a.id AS TEXT))
  AND NOT EXISTS (SELECT 1 FROM agent_invite_codes ic WHERE ic.agent_id = a.id AND ic.consumed_uses > 0)
  AND NOT EXISTS (SELECT 1 FROM agent_referrals r WHERE r.billing_parent_id = a.id)
  AND NOT EXISTS (SELECT 1 FROM accounts ch WHERE ch.billing_parent_id = a.id AND ch.status != 'deleted')
ORDER BY a.id
"""


def db_path(override: str | None = None) -> Path:
    if override:
        return Path(override)
    env = os.environ.get("DATABASE_URL", "").strip()
    if "///" in env:
        candidate = Path(env.split("///")[-1])
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    # 容器内为挂载后的 /app/data/；宿主机会有一个空的同名占位文件，需跳过。
    repo_default = Path(__file__).resolve().parents[1] / "data" / "team_manage.db"
    if repo_default.is_file() and repo_default.stat().st_size > 0:
        return repo_default
    container_default = Path("/app/data/team_manage.db")
    if container_default.is_file() and container_default.stat().st_size > 0:
        return container_default
    return repo_default


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="真正执行删除（默认只预览）")
    parser.add_argument("--db", default=None, help="数据库文件路径（默认自动解析）")
    args = parser.parse_args()

    path = db_path(args.db)
    if not path.exists():
        print(f"数据库不存在: {path}")
        return 1
    con = sqlite3.connect(str(path), timeout=60)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    rows = [dict(r) for r in con.execute(CANDIDATE_SQL)]
    print(f"候选代理（零痕迹）: {len(rows)}")
    for r in rows[:20]:
        print(f"  id={r['id']:<5} {r['status']:<8} {r['email']}")
    if len(rows) > 20:
        print(f"  ... 其余 {len(rows) - 20} 个")

    if not args.apply:
        print("\n[dry-run] 未做任何修改。加 --apply 才会删除。")
        return 0

    ids = [r["id"] for r in rows]
    if not ids:
        print("没有需要清理的代理。")
        return 0
    placeholders = ",".join("?" * len(ids))
    try:
        con.execute("BEGIN IMMEDIATE")
        # 先删自身结算关系行，再删账号（与后台永久删除逻辑一致）。
        con.execute(f"DELETE FROM agent_referrals WHERE agent_id IN ({placeholders})", ids)
        deleted = con.execute(
            f"DELETE FROM accounts WHERE id IN ({placeholders}) AND role='agent'", ids
        ).rowcount
        con.commit()
        print(f"\n已永久删除代理账号: {deleted}")
    except Exception as exc:
        con.rollback()
        print(f"删除失败，已回滚: {exc}")
        return 1
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
