"""资产管理的 QMT 测试盘账户及桥接配置。"""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path


SIMULATED_ACCOUNT_ID = "99021736"
_DOTENV_PATH = Path(__file__).resolve().parents[1] / ".env"
_DOTENV_LINE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def _read_dotenv(path: Path | None) -> dict[str, str]:
    if path is None or not path.is_file():
        return {}
    try:
        content = path.read_text(encoding="utf-8-sig")
    except OSError:
        return {}
    values: dict[str, str] = {}
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _DOTENV_LINE.match(line)
        if not match:
            continue
        key, raw_value = match.group(1), match.group(2).strip()
        if len(raw_value) >= 2 and raw_value[0] == raw_value[-1] and raw_value[0] in {"'", '"'}:
            value = raw_value[1:-1]
        else:
            value = raw_value.split(" #", 1)[0].strip()
        values[key] = value
    return values


@dataclass(frozen=True)
class QmtAssetConfig:
    account_id: str
    order_account_id: str
    vk_url: str | None = field(repr=False)

    @classmethod
    def from_env(cls, *, dotenv_path: Path | None = _DOTENV_PATH) -> "QmtAssetConfig":
        dotenv = _read_dotenv(dotenv_path)
        if "ASSET_QMT_TEST_ACCOUNT_ID" in os.environ:
            raw_account = os.environ["ASSET_QMT_TEST_ACCOUNT_ID"]
        elif "ASSET_QMT_TEST_ACCOUNT_ID" in dotenv:
            raw_account = dotenv["ASSET_QMT_TEST_ACCOUNT_ID"]
        else:
            raw_account = SIMULATED_ACCOUNT_ID

        if "ASSET_QMT_TEST_VK_URL" in os.environ:
            raw_vk_url: str | None = os.environ["ASSET_QMT_TEST_VK_URL"]
        elif "ASSET_QMT_TEST_VK_URL" in dotenv:
            raw_vk_url = dotenv["ASSET_QMT_TEST_VK_URL"]
        else:
            raw_vk_url = None
        vk_url = raw_vk_url.strip() if raw_vk_url is not None else None

        return cls(
            account_id=raw_account.strip(),
            order_account_id=os.getenv("ASSET_QMT_TEST_ORDER_ACCOUNT_ID", "").strip(),
            vk_url=vk_url or None,
        )

    def permits_orders_for(self, account_id: str) -> bool:
        return bool(self.order_account_id) and self.order_account_id == self.account_id == account_id
