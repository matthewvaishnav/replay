"""replay output formatters — ansible (default), shell, terraform"""
from replay.formatters.shell     import generate_shell
from replay.formatters.terraform import generate_terraform

__all__ = ["generate_shell", "generate_terraform"]
