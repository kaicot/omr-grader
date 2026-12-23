"""OMR Grader package metadata."""

import os

# NumPy's OpenBLAS reserves about 30 MB of commit charge per processor thread in every process,
# scan workers included, for matrix sizes this program never uses.  Set before NumPy loads.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

__version__ = "4.11.1"

__all__ = ["__version__"]
