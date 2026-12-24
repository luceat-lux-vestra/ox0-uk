"""Integrate the real private local receipt ledger with the fake Notion model.

No actual Notion client, network code, credential handling, create/update
transport, permission or publication behavior. The caller must explicitly
create or open an owner-private local ledger context. Default is no new
intents, receipts or fake creates; execute=True affects only synthetic
in-memory pages and the authorized local ledger.
"""
from hub_projection import require
from fake_seed_protocol import FakeSeedAdapter, _simulate_checked
from durable_ledger import DurableLedger


def simulate_durable(plan, adapter, ledger, *, execute=False):
    require(type(adapter) is FakeSeedAdapter and type(ledger) is DurableLedger
            and type(execute) is bool, "exact fake adapter and local ledger required")
    require(ledger.private is True and ledger.durable is True and ledger.exclusive is True,
            "local ledger must be open and exclusively held")
    report=_simulate_checked(plan,adapter,ledger,execute=execute)
    return {**report,"ledger_mode":"LOCAL_SQLITE","live_notion_writes":0}
