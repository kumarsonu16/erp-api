from decimal import Decimal

from app.sales.words import amount_in_words


def test_words_lakh_crore_paise():
    assert (
        amount_in_words(Decimal("100050.50"))
        == "Rupees One Lakh Fifty and Fifty Paise Only"
    )
    assert amount_in_words(Decimal(500)) == "Rupees Five Hundred Only"
    assert (
        amount_in_words(Decimal(12345678))
        == "Rupees One Crore Twenty Three Lakh Forty Five Thousand Six Hundred "
        "Seventy Eight Only"
    )
    assert amount_in_words(Decimal(0)) == "Rupees Zero Only"
    assert amount_in_words(Decimal("0.05")) == "Rupees Zero and Five Paise Only"
    assert amount_in_words(Decimal("1.01")) == "Rupees One and One Paise Only"
    assert amount_in_words(Decimal(1000000000)) == "Rupees One Hundred Crore Only"
