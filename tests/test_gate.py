import pytest

from voiceqa.gate import NO_COMPANION, GateError, Policy, Target, check, decide, origin
from voiceqa.profile import Environment

ALLOW = Policy()
OBSERVE = Policy(writes="observe")


def button(name: str, dialog: str | None = None) -> Target:
    return Target(f'button "{name}"', name, dialog)


@pytest.mark.parametrize(
    "name",
    [
        "Delete",
        "DELETE ITEM",
        "Deleting...",
        "Confirm deletion",
        "Remove",
        "removes the row",
        "Send",
        "Sending",
        "Resend code",
        "Pay now",
        "Pay $42.00",
        "Make a payment",
        "Submit payment",
        "Confirm your payment",
        "Complete payments",
        "Buy",
        "buying guide",
        "Purchase",
        "Checkout",
        "Proceed to checkout",
        "Place your order",
        "Transfer",
        "transferring",
        "Change password",
        "Reset your password",
        "Update credentials",
        "Password reset",
        "Rotate API key",
        "Erase all data",
    ],
)
def test_destructive_names_wait_for_confirmation(name: str) -> None:
    verdict = check(ALLOW, button(name))
    assert verdict.decision == "needs_confirmation"
    assert verdict.reason.startswith(f'button "{name}" reads as "')


@pytest.mark.parametrize(
    "name",
    [
        "Save",
        "Submit",
        "Sign in",
        "Log in",
        "Password",
        "Deleted items",
        "Sent",
        "Postcard",
        "Payload",
        "Removed",
        "Spending",
        "Transferred",
        "Order history",
        "PD Payment Demo Clinic TIN 900000001",
        "Payments",
        "Payment history",
        "Payment method",
        "",
    ],
)
def test_ordinary_names_go_through(name: str) -> None:
    assert check(ALLOW, button(name)).decision == "allow"
    assert check(OBSERVE, button(name)).decision == "allow"


@pytest.mark.parametrize(
    "name", ["Cancel", "close", "Back", "Go back", "No", "Dismiss", "Keep it", "Don't send"]
)
def test_back_out_buttons_are_exempt_inside_a_risky_dialog(name: str) -> None:
    dialog = "Delete report 12? This cannot be undone."
    assert check(ALLOW, button(name, dialog)).decision == "allow"
    assert check(OBSERVE, button(name, dialog)).decision == "allow"


def test_the_dialog_text_makes_a_plain_button_risky() -> None:
    verdict = check(ALLOW, button("OK", "Delete report 12? This cannot be undone."))
    assert verdict.decision == "needs_confirmation"
    assert verdict.reason == 'button "OK" reads as "Delete" (the dialog it is in)'
    assert check(ALLOW, button("OK", "Saved.")).decision == "allow"


def test_observe_denies_every_destructive_target() -> None:
    verdict = check(OBSERVE, button("Delete"))
    assert verdict.decision == "deny"
    assert 'writes = "observe" refuses it' in verdict.reason
    assert check(OBSERVE, button("Yes", "Send this invoice?")).decision == "deny"
    assert check(Policy(writes="observe", confirm=False), button("Pay")).decision == "deny"


def test_confirm_false_lets_destructive_targets_through() -> None:
    verdict = check(Policy(confirm=False), button("Delete"))
    assert verdict.decision == "allow"
    assert "confirm = false" in verdict.reason


def test_test_accounts_acts_like_allow_for_now() -> None:
    policy = Policy(writes="test-accounts")
    assert check(policy, button("Save")).decision == "allow"
    assert check(policy, button("Delete")).decision == "needs_confirmation"


def test_without_the_companion_a_confirmation_is_a_refusal() -> None:
    verdict = decide(ALLOW, button("Delete"))
    assert verdict.decision == "deny"
    assert verdict.reason == f'button "Delete" reads as "Delete": {NO_COMPANION}'
    assert decide(ALLOW, button("Save")).decision == "allow"
    assert decide(OBSERVE, button("Delete")) == check(OBSERVE, button("Delete"))


def test_arguments_narrow_and_never_widen() -> None:
    assert ALLOW.narrow(writes="observe").writes == "observe"
    assert ALLOW.narrow(writes="test-accounts").writes == "test-accounts"
    assert OBSERVE.narrow(writes="observe") == OBSERVE
    assert ALLOW.narrow(dry_run=True).dry_run
    assert Policy(dry_run=True).narrow(dry_run=False).dry_run  # a dry run stays one
    with pytest.raises(GateError, match="looser"):
        OBSERVE.narrow(writes="allow")
    with pytest.raises(GateError, match="looser"):
        Policy(writes="test-accounts").narrow(writes="allow")
    with pytest.raises(GateError, match="must be one of"):
        ALLOW.narrow(writes="anything")


def test_observe_blocks_unsafe_requests_to_every_host() -> None:
    policy = Policy(writes="observe", origins=frozenset({"http://127.0.0.1:8000"}))
    assert policy.blocks("POST", "http://127.0.0.1:8000/graphql")
    assert policy.blocks("delete", "http://127.0.0.1:8000/api/items/7")
    for method in ("GET", "HEAD", "OPTIONS"):
        assert not policy.blocks(method, "http://127.0.0.1:8000/api/items")
    assert policy.blocks("POST", "https://api.other-host.example.com/save")
    assert not Policy(origins=policy.origins).blocks("POST", "http://127.0.0.1:8000/graphql")
    assert OBSERVE.blocks("POST", "https://anywhere.example.com/graphql")


def test_origins_are_normalised() -> None:
    assert origin("http://LOCALHOST/x") == "http://localhost:80"
    assert origin("https://shop.example.com/a?b") == "https://shop.example.com:443"
    assert origin("http://127.0.0.1:5173") == "http://127.0.0.1:5173"
    assert origin("not a url") == ""
    assert origin("http://host:99999/") == ""


def test_policy_from_an_environment() -> None:
    env = Environment(url="https://shop.example.com", writes="observe", confirm=False)
    policy = Policy.for_environment(env)
    assert policy == Policy("observe", False, frozenset({"https://shop.example.com:443"}))
    assert Environment(url="http://localhost:5173").confirm is True
