from typing import Literal, cast

ListCollectionsEndpointCatalogCollectionsGetSortDir = Literal["asc", "desc"]

LIST_COLLECTIONS_ENDPOINT_CATALOG_COLLECTIONS_GET_SORT_DIR_VALUES: set[
    ListCollectionsEndpointCatalogCollectionsGetSortDir
] = {
    "asc",
    "desc",
}


def check_list_collections_endpoint_catalog_collections_get_sort_dir(
    value: str,
) -> ListCollectionsEndpointCatalogCollectionsGetSortDir:
    if value in LIST_COLLECTIONS_ENDPOINT_CATALOG_COLLECTIONS_GET_SORT_DIR_VALUES:
        return cast(ListCollectionsEndpointCatalogCollectionsGetSortDir, value)
    raise TypeError(
        f"Unexpected value {value!r}. Expected one of {LIST_COLLECTIONS_ENDPOINT_CATALOG_COLLECTIONS_GET_SORT_DIR_VALUES!r}"
    )
