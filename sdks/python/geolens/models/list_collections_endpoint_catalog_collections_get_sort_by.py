from typing import Literal, cast

ListCollectionsEndpointCatalogCollectionsGetSortBy = Literal[
    "created_at", "name", "updated_at"
]

LIST_COLLECTIONS_ENDPOINT_CATALOG_COLLECTIONS_GET_SORT_BY_VALUES: set[
    ListCollectionsEndpointCatalogCollectionsGetSortBy
] = {
    "created_at",
    "name",
    "updated_at",
}


def check_list_collections_endpoint_catalog_collections_get_sort_by(
    value: str,
) -> ListCollectionsEndpointCatalogCollectionsGetSortBy:
    if value in LIST_COLLECTIONS_ENDPOINT_CATALOG_COLLECTIONS_GET_SORT_BY_VALUES:
        return cast(ListCollectionsEndpointCatalogCollectionsGetSortBy, value)
    raise TypeError(
        f"Unexpected value {value!r}. Expected one of {LIST_COLLECTIONS_ENDPOINT_CATALOG_COLLECTIONS_GET_SORT_BY_VALUES!r}"
    )
