import pytest

from dark_factory.redaction import MASK, redact


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("sk-or-v1-" + "A" * 20, MASK),
        ("found sk-or-v1-" + "b" * 24 + " here", f"found {MASK} here"),
    ],
)
def test_openrouter_keys_are_masked(text, expected):
    assert redact(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("aUtHoRiZaTiOn: bEaReR abc.def-123", f"aUtHoRiZaTiOn: bEaReR {MASK}"),
        (
            "Authorization: Bearer eyJheader.eyJpayload.signature",
            f"Authorization: Bearer {MASK}",
        ),
        (
            "before Authorization:  Bearer   token_1+/= after",
            f"before Authorization:  Bearer   {MASK} after",
        ),
    ],
)
def test_bearer_tokens_are_masked_and_prefixes_are_preserved(text, expected):
    assert redact(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "https://x.test/?api_key=secret&next=1",
            f"https://x.test/?api_key={MASK}&next=1",
        ),
        (
            "https://x.test/?access_token=secret#frag",
            f"https://x.test/?access_token={MASK}#frag",
        ),
        ("https://x.test/?token=secret rest", f"https://x.test/?token={MASK} rest"),
        ("https://x.test/?key=secret' rest", f"https://x.test/?key={MASK}' rest"),
        (
            'https://x.test/?api_key=secret" rest',
            f'https://x.test/?api_key={MASK}" rest',
        ),
        ("https://x.test/?access_token=secret", f"https://x.test/?access_token={MASK}"),
    ],
)
def test_query_secret_values_stop_at_boundaries(text, expected):
    assert redact(text) == expected


def test_each_query_secret_name_and_multiple_parameters_are_masked():
    text = (
        "https://x.test/?api_key=one&access_token=two&token=three&key=four&other=five"
    )
    assert redact(text) == (
        f"https://x.test/?api_key={MASK}&access_token={MASK}&token={MASK}"
        f"&key={MASK}&other=five"
    )


def test_unrelated_parameters_and_plain_text_are_unchanged():
    assert redact("https://x.test/?monkey=x&other=y&key=") == (
        "https://x.test/?monkey=x&other=y&key="
    )
    assert (
        redact("ordinary text with no credentials")
        == "ordinary text with no credentials"
    )


def test_header_and_query_secret_in_surrounding_text():
    text = 'curl -H "Authorization: Bearer abc.def-123" https://x.io/a?key=SECRET&b=1#f'
    assert redact(text) == (
        f'curl -H "Authorization: Bearer {MASK}" https://x.io/a?key={MASK}&b=1#f'
    )
