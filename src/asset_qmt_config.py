"""资产管理的 QMT 测试盘账户及桥接配置。"""

import os
from dataclasses import dataclass, field


SIMULATED_ACCOUNT_ID = "86962531"


@dataclass(frozen=True)
class QmtAssetConfig:
    account_id: str
    order_account_id: str
    vk_url: str | None = field(repr=False)

    @classmethod
    def from_env(cls) -> "QmtAssetConfig":
        return cls(
            account_id=os.getenv("ASSET_QMT_TEST_ACCOUNT_ID", SIMULATED_ACCOUNT_ID).strip(),
            order_account_id=os.getenv("ASSET_QMT_TEST_ORDER_ACCOUNT_ID", "").strip(),
            vk_url=os.getenv("ASSET_QMT_TEST_VK_URL"),
        )

    def permits_orders_for(self, account_id: str) -> bool:
        return bool(self.order_account_id) and self.order_account_id == self.account_id == account_id
