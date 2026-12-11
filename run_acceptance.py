#!/usr/bin/env python3
from __future__ import annotations

import sys

from iommu_domain_dma_ownership_validator.cli import main

if __name__ == "__main__":
    raise SystemExit(main(["acceptance", *sys.argv[1:]]))
