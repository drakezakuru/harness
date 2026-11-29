"""Коды кнопок бота: у каждого действия свой неизменный номер (повтор номера молча сделал бы два действия одним)."""

from swarmdeck.bot.callbacks import Action


def test_every_action_has_its_own_number():
    assert len(Action.__members__) == len(set(Action)), "два действия делят один номер"
    assert len({member.value for member in Action}) == len(Action)


def test_numbers_fit_the_one_byte_action_field_of_the_encoded_callback():
    assert all(0 <= member.value < 256 for member in Action)  # поле действия — один байт (`>B`)
