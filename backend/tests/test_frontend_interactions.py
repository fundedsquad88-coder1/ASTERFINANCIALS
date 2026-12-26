from pathlib import Path
import re


ASSETS = Path(__file__).resolve().parents[2] / "app" / "src" / "main" / "assets"


def test_auto_invest_basic_and_pro_tiers_are_present():
    html = (ASSETS / "index.html").read_text(encoding="utf-8")
    for amount in ("10", "25", "50", "100", "250", "500",
                   "1000", "2500", "5000", "10000", "25000", "50000"):
        assert f'data-a="{amount}"' in html
    assert 'data-amount-tier="basic"' in html
    assert 'data-amount-tier="pro"' in html


def test_multi_element_handlers_use_query_all_not_query_one():
    html = (ASSETS / "index.html").read_text(encoding="utf-8")
    # Remove the querySelectorAll token first so it cannot be mistaken for querySelector.
    single_selector_view = html.replace("$$", "")
    broken = (
        "$('[data-amount-tier]').forEach",
        "$('#amtChips [data-a]').forEach",
        "$( '#amtChips .chip' ).forEach",
        "$('button',nets).forEach",
    )
    for expression in broken:
        assert expression not in single_selector_view, f"Broken single-element selector remains: {expression}"
    assert "$$('[data-amount-tier]').forEach" in html
    assert "$$('#amtChips [data-a]').forEach" in html


def test_team_referral_controls_exist_for_team_script():
    html = (ASSETS / "index.html").read_text(encoding="utf-8")
    for element_id in ("teamReferralCode", "copyTeamCode", "teamCodeHint",
                       "teamPyr", "teamLevelTabs", "teamMembers"):
        assert f'id="{element_id}"' in html


def test_wallet_deposit_and_withdraw_controls_are_wired():
    html = (ASSETS / "index.html").read_text(encoding="utf-8")
    assert 'id="deposit"' in html
    assert "$('#deposit').onclick=treasuryDepositSheet" in html
    assert 'id="withdraw"' in html
    assert "$('#withdraw').onclick=withdrawSheet" in html
