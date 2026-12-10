"""ext4peek: read-only access to ext2/3/4 filesystems from any OS, in pure Python."""

__version__ = "0.1.0"

from .device import Device, Slice, read_partitions  # noqa: E402,F401
from .ext4 import Ext4, Ext4Error  # noqa: E402,F401
