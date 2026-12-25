"""兼容转出口：字段目录契约已归到 `mortis.plugin_api.spec`，核心内部继续从这里导入。"""

from mortis.plugin_api.spec import (
    COLUMN_VALUE_TYPES,
    KEY_PATTERN,
    LEVELS,
    STORE_VALUE_TYPES,
    TARGET_ATTRIBUTE,
    AppliesTo,
    DataTypeSpec,
    FieldSpec,
    StoredIn,
    Structure,
    ValueType,
    validate_data_type,
)

__all__ = [
    "COLUMN_VALUE_TYPES",
    "KEY_PATTERN",
    "LEVELS",
    "STORE_VALUE_TYPES",
    "TARGET_ATTRIBUTE",
    "AppliesTo",
    "DataTypeSpec",
    "FieldSpec",
    "StoredIn",
    "Structure",
    "ValueType",
    "validate_data_type",
]