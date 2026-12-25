"""来源顺序的默认种子。核心目录和内置来源、插件类型共用。"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from mortis.db.models import SourceOrder


def seed_orders(session: Session, data_type_id: str, orders: dict[str, list[str]]) -> None:
    """只补还没有行的字段。字段行没列出的整体来源记为排除，表示这个字段只用列出的来源。"""
    existing = set(
        session.scalars(
            select(SourceOrder.field_key).where(SourceOrder.data_type_id == data_type_id)
        )
    )
    whole = orders.get("", [])
    for field_key, sources in orders.items():
        if field_key in existing:
            continue
        excluded = [] if field_key == "" else [s for s in whole if s not in sources]
        for position, source in enumerate([*sources, *excluded]):
            session.add(
                SourceOrder(
                    data_type_id=data_type_id,
                    field_key=field_key,
                    source=source,
                    position=position,
                    is_excluded=int(source in excluded),
                )
            )
    session.flush()