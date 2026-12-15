from typing import Literal, cast

DistributionCreateDistributionType = Literal[
    "api",
    "download",
    "offlineAccess",
    "ogc_features",
    "ogc_wfs",
    "ogc_wms",
    "ogcService",
    "vector_tiles",
    "webApp",
]

DISTRIBUTION_CREATE_DISTRIBUTION_TYPE_VALUES: set[
    DistributionCreateDistributionType
] = {
    "api",
    "download",
    "offlineAccess",
    "ogc_features",
    "ogc_wfs",
    "ogc_wms",
    "ogcService",
    "vector_tiles",
    "webApp",
}


def check_distribution_create_distribution_type(
    value: str,
) -> DistributionCreateDistributionType:
    if value in DISTRIBUTION_CREATE_DISTRIBUTION_TYPE_VALUES:
        return cast(DistributionCreateDistributionType, value)
    raise TypeError(
        f"Unexpected value {value!r}. Expected one of {DISTRIBUTION_CREATE_DISTRIBUTION_TYPE_VALUES!r}"
    )
