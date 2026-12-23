from __future__ import annotations

from typing import TypeAlias

from .adp_recruiting import AdpRecruitingAdapter
from .apple import AppleAdapter
from .ashby import AshbyAdapter
from .base import JobAdapter
from .bosch import BoschAdapter
from .brose import BroseAdapter
from .csod import CsodAdapter
from .dayforce import DayforceAdapter
from .discovered_api import DiscoveredApiAdapter
from .eightfold import EightfoldAdapter
from .greenhouse import GreenhouseAdapter
from .html_multi_index import HtmlMultiIndexAdapter
from .html_paginated import HtmlPaginatedAdapter
from .icims_attract import IcimsAttractAdapter
from .jobright_minisite import JobrightMinisiteAdapter
from .lever import LeverAdapter
from .oracle_hcm import OracleHcmAdapter
from .paycom import PaycomAdapter
from .paylocity import PaylocityAdapter
from .phenom import PhenomAdapter
from .rippling import RipplingAdapter
from .smartrecruiters import SmartRecruitersAdapter
from .stealth_html import StealthHtmlAdapter
from .successfactors_rmk import SuccessFactorsRmkAdapter
from .successfactors_rmk_v2 import SuccessFactorsRmkV2Adapter
from .ultipro import UltiProAdapter
from .unsupported import UnsupportedAdapter
from .workday import WorkdayAdapter
from .ycombinator import YCombinatorAdapter
from .zf import ZfAdapter

AdapterType: TypeAlias = type[JobAdapter]
ADAPTERS: dict[str, AdapterType] = {
    "workday": WorkdayAdapter,
    "successfactors_rmk": SuccessFactorsRmkAdapter,
    "successfactors_rmk_v2": SuccessFactorsRmkV2Adapter,
    "lever": LeverAdapter,
    "rippling": RipplingAdapter,
    "ashby": AshbyAdapter,
    "greenhouse": GreenhouseAdapter,
    "oracle_hcm": OracleHcmAdapter,
    "phenom": PhenomAdapter,
    "smartrecruiters": SmartRecruitersAdapter,
    "paycom": PaycomAdapter,
    "paylocity": PaylocityAdapter,
    "ultipro": UltiProAdapter,
    "html_paginated": HtmlPaginatedAdapter,
    "html_multi_index": HtmlMultiIndexAdapter,
    "discovered_api": DiscoveredApiAdapter,
    "stealth_html": StealthHtmlAdapter,
    "adp_recruiting": AdpRecruitingAdapter,
    "apple": AppleAdapter,
    "eightfold": EightfoldAdapter,
    "bosch": BoschAdapter,
    "brose": BroseAdapter,
    "csod": CsodAdapter,
    "zf": ZfAdapter,
    "dayforce": DayforceAdapter,
    "icims_attract": IcimsAttractAdapter,
    "ycombinator": YCombinatorAdapter,
    "jobright_minisite": JobrightMinisiteAdapter,
    "unsupported": UnsupportedAdapter,
}


def adapter_class(name: str) -> AdapterType:
    try:
        return ADAPTERS[name]
    except KeyError as exc:
        raise ValueError(f"Unknown adapter: {name}") from exc
