"""Source files the code tests share."""

SRC = b'''from util import fmt\n\nclass Invoice:\n    """Bill."""\n    def total(self):\n        return fmt(self.sum())\n    def sum(self):\n        return 1\n'''
UTIL = b'"""Formatting.\n\nMore."""\ndef fmt(x):\n    return str(x)\n'
