from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[2]
ASSETS = ROOT / "app" / "src" / "main" / "assets"


def _html():
    return (ASSETS / "index.html").read_text(encoding="utf-8")


def test_basic_and_pro_amounts_are_present_and_wired_to_illustration():
    html = _html()
    basic = set(re.findall(r'data-tier="basic" data-a="(\d+)"', html))
    pro = set(re.findall(r'data-tier="pro" data-a="(\d+)"', html))
    assert basic == {"10", "25", "50", "100", "250", "500"}
    assert pro == {"1000", "2500", "5000", "10000", "25000", "50000"}
    assert "$$('[data-amount-tier]').forEach" in html
    assert "$$('#amtChips [data-a]').forEach" in html
    assert "$('#amtChips').addEventListener('click'" in html
    assert "function projection()" in html
    assert "[hidden]{display:none!important}" in (ASSETS / "v39-auto-invest.css").read_text(encoding="utf-8")


def test_no_single_element_query_is_used_as_a_collection():
    html = _html()
    # querySelector returns one element; calling forEach on it aborts later UI setup.
    assert re.search(r"(?<!\$)\$\([^)]*\)\s*\.forEach\s*\(", html) is None


def test_wallet_deposit_controls_are_present_and_connected():
    html = _html()
    assert 'id="deposit"' in html
    assert 'id="homeDeposit"' in html
    assert "$('#deposit').onclick=treasuryDepositSheet" in html
    assert "$('#homeDeposit').addEventListener('click'" in html
    assert "function treasuryDepositSheet()" in html
    assert "nets.addEventListener('click'" in html


def test_nine_level_team_controls_are_present_and_connected():
    html = _html()
    for element_id in ("teamPyr", "teamLevelTabs", "teamMembers", "teamReferralCode", "copyTeamCode"):
        assert f'id="{element_id}"' in html
    assert "const TEAM_RATES=[10,3,2,1,1,1,1,1,1]" in html
    assert "$('#teamPyr').addEventListener('click'" in html
    assert "$('#teamLevelTabs').addEventListener('click'" in html
    assert "async function loadTeam()" in html
    assert "apiCall('/v1/team')" in html
