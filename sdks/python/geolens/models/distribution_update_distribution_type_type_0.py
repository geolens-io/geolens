from typing import Literal, cast

DistributionUpdateDistributionTypeType0 = Literal[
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

DISTRIBUTION_UPDATE_DISTRIBUTION_TYPE_TYPE_0_VALUES: set[
    DistributionUpdateDistributionTypeType0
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


def check_distribution_update_distribution_type_type_0(
    value: str,
) -> DistributionUpdateDistributionTypeType0:
    if value in DISTRIBUTION_UPDATE_DISTRIBUTION_TYPE_TYPE_0_VALUES:
        return cast(DistributionUpdateDistributionTypeType0, value)
    raise TypeError(
        f"Unexpected value {value!r}. Expected one of {DISTRIBUTION_UPDATE_DISTRIBUTION_TYPE_TYPE_0_VALUES!r}"
    )
