"""Vendor adapter packages (OpenD/Futu and Longbridge).

Keep package initialization lightweight: importing ``src.adapters`` must never
eagerly import vendor SDKs, ``pandas``, or ``numpy``.
"""
