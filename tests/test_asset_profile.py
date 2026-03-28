"""Tests for asset class classification."""

import pytest
from analysis.asset_profile import AssetClass, get_asset_class


def test_crypto_instruments():
    assert get_asset_class("BTC-USDT-SWAP") == AssetClass.CRYPTO
    assert get_asset_class("ETH-USDT-SWAP") == AssetClass.CRYPTO
    assert get_asset_class("SOL-USDT-SWAP") == AssetClass.CRYPTO
    assert get_asset_class("XRP-USDT-SWAP") == AssetClass.CRYPTO


def test_stock_instruments():
    assert get_asset_class("AAPL-USDT-SWAP") == AssetClass.STOCK
    assert get_asset_class("NVDA-USDT-SWAP") == AssetClass.STOCK
    assert get_asset_class("TSLA-USDT-SWAP") == AssetClass.STOCK
    assert get_asset_class("SPY-USDT-SWAP") == AssetClass.STOCK
    assert get_asset_class("QQQ-USDT-SWAP") == AssetClass.STOCK


def test_commodity_instruments():
    assert get_asset_class("XAU-USDT-SWAP") == AssetClass.COMMODITY
    assert get_asset_class("XAG-USDT-SWAP") == AssetClass.COMMODITY


def test_unknown_defaults_to_crypto():
    # Unknown tickers default to CRYPTO (safe — all signals included)
    assert get_asset_class("UNKN-USDT-SWAP") == AssetClass.CRYPTO
