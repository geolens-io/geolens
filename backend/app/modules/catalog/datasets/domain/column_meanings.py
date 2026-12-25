"""What each column of a dataset means, beside its name and type."""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.datasets.domain.schemas import ColumnInfo
from app.modules.catalog.datasets.domain.service import list_attributes
from app.platform.value_labels import value_labels_bytes

# Across one dataset's columns. A dataset may store 1 MB of labels, which a
# detail response would carry to every reader.
MAX_INLINE_VALUE_LABEL_BYTES = 32 * 1024


async def with_column_meanings(
    db: AsyncSession, dataset_id: uuid.UUID, columns: list[ColumnInfo]
) -> list[ColumnInfo]:
    """``columns`` with their role, title, description, units and code labels.

    Label sets are kept whole, smallest first, while they fit in
    ``MAX_INLINE_VALUE_LABEL_BYTES``. A column whose set doesn't fit reports
    only its ``value_label_count``.
    """
    names = {column.name for column in columns}
    attributes = {
        a.field_name: a
        for a in await list_attributes(db, dataset_id)
        if a.field_name in names
    }
    sizes = {
        name: value_labels_bytes(a.value_labels)
        for name, a in attributes.items()
        if a.value_labels
    }
    inline: set[str] = set()
    left = MAX_INLINE_VALUE_LABEL_BYTES
    for name in sorted(sizes, key=sizes.__getitem__):
        left -= sizes[name]
        if left < 0:
            break
        inline.add(name)
    return [
        column.model_copy(
            update={
                "semantic_role": attribute.semantic_role,
                "title": attribute.title,
                "description": attribute.description,
                "units": attribute.units,
                "value_labels": (
                    attribute.value_labels if column.name in inline else None
                ),
                "value_label_count": (
                    len(attribute.value_labels) if attribute.value_labels else None
                ),
            }
        )
        if (attribute := attributes.get(column.name))
        else column
        for column in columns
    ]
