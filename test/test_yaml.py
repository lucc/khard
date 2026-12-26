"""Tests for the custom YAML format."""

# pylint: disable=missing-docstring

import copy
import datetime
import unittest
from io import StringIO
from unittest import mock

import vobject
from ruamel.yaml import YAML

import khard.helpers
from khard.contacts import Contact

from .helpers import TestYAMLEditable as create_test_card


def to_yaml(data):
    if "First name" not in data:
        data["First name"] = "Nobody"
    stream = StringIO()
    YAML().dump(data, stream)
    return stream.getvalue()


def parse_yaml(yaml: str = "") -> Contact:
    """Parse some yaml string into a Contact

    :param yaml: the yaml input string to parse
    :returns: the parsed Contact
    """
    return Contact.from_yaml(
        address_book=mock.Mock(path="foo-path"),
        yaml=yaml,
        supported_private_objects=[],
        version="3.0",
        localize_dates=False,
    )


class EmptyFieldsAndSpaces(unittest.TestCase):
    def test_formatted_name_only_round_trip(self):
        for version in ("3.0", "4.0"):
            with self.subTest(version=version):
                card = Contact.from_yaml(
                    address_book=mock.Mock(path="foo-path"),
                    yaml=(
                        "Formatted name: Accounts desk\n"
                        "Email:\n  work: desk@example.org\n"
                    ),
                    supported_private_objects=[],
                    version=version,
                    localize_dates=False,
                )
                self.assertEqual(card.formatted_name, "Accounts desk")
                self.assertFalse(card.first_name)
                self.assertFalse(card.last_name)
                saved = vobject.readOne(card.vcard.serialize())
                self.assertEqual(saved.fn.value, "Accounts desk")
                self.assertEqual(saved.email.value, "desk@example.org")

    def test_formatted_name_only_rejects_blank(self):
        with self.assertRaises(ValueError):
            parse_yaml('Formatted name: "  "')

    def test_empty_birthday_in_yaml_input(self):
        empty_birthday = "First name: foo\nBirthday:"
        with mock.patch("khard.contacts.logger"):
            x = parse_yaml(empty_birthday)
        self.assertIsNone(x.birthday)

    def test_only_spaces_in_birthday_in_yaml_input(self):
        spaces_birthday = "First name: foo\nBirthday:  "
        with mock.patch("khard.contacts.logger"):
            x = parse_yaml(spaces_birthday)
        self.assertIsNone(x.birthday)

    def test_empty_anniversary_in_yaml_input(self):
        empty_anniversary = "First name: foo\nAnniversary:"
        with mock.patch("khard.contacts.logger"):
            x = parse_yaml(empty_anniversary)
        self.assertIsNone(x.anniversary)

    def test_empty_organisation_in_yaml_input(self):
        empty_organisation = "First name: foo\nOrganisation:"
        with mock.patch("khard.contacts.logger"):
            x = parse_yaml(empty_organisation)
        self.assertListEqual(x.organisations, [])

    def test_empty_nickname_in_yaml_input(self):
        empty_nickname = "First name: foo\nNickname:"
        with mock.patch("khard.contacts.logger"):
            x = parse_yaml(empty_nickname)
        self.assertListEqual(x.nicknames, [])

    def test_empty_role_in_yaml_input(self):
        empty_role = "First name: foo\nRole:"
        with mock.patch("khard.contacts.logger"):
            x = parse_yaml(empty_role)
        self.assertListEqual(x.roles, [])

    def test_empty_title_in_yaml_input(self):
        empty_title = "First name: foo\nTitle:"
        with mock.patch("khard.contacts.logger"):
            x = parse_yaml(empty_title)
        self.assertListEqual(x.titles, [])

    def test_empty_categories_in_yaml_input(self):
        empty_categories = "First name: foo\nCategories:"
        with mock.patch("khard.contacts.logger"):
            x = parse_yaml(empty_categories)
        self.assertListEqual(x.categories, [])

    def test_empty_webpage_in_yaml_input(self):
        empty_webpage = "First name: foo\nWebpage:"
        with mock.patch("khard.contacts.logger"):
            x = parse_yaml(empty_webpage)
        self.assertListEqual(x.webpages, [])

    def test_empty_note_in_yaml_input(self):
        empty_note = "First name: foo\nNote:"
        with mock.patch("khard.contacts.logger"):
            x = parse_yaml(empty_note)
        self.assertListEqual(x.notes, [])

    def test_empty_kind_in_yaml_input(self):
        empty_kind = "First name: foo\nKind:"
        with mock.patch("khard.contacts.logger"):
            x = parse_yaml(empty_kind)
        self.assertEqual(x.kind, "individual")


class yaml_ablabel(unittest.TestCase):
    def test_ablabelled_url_in_yaml_input(self):
        ablabel_url = (
            "First name: foo\nWebpage:\n - http://example.com\n"
            " - github: https://github.com/scheibler/khard"
        )
        with mock.patch("khard.contacts.logger"):
            x = parse_yaml(ablabel_url)
        self.assertListEqual(
            x.webpages,
            ["http://example.com", {"github": "https://github.com/scheibler/khard"}],
        )


class UpdateVcardWithYamlUserInput(unittest.TestCase):
    _date = datetime.datetime(2000, 1, 1)
    _datetime = datetime.datetime(2013, 4, 2, 13, 14, 15)
    _no_year = datetime.datetime(1900, 1, 1)

    def test_update_org_simple(self):
        card = create_test_card()
        data = {"Organisation": "Foo"}
        data = to_yaml(data)
        card.update(data)
        self.assertListEqual(card.organisations, [["Foo"]])

    def test_update_org_multi(self):
        card = create_test_card()
        orgs = ["foo", "bar", "baz"]
        data = {"Organisation": orgs}
        data = to_yaml(data)
        card.update(data)
        self.assertListEqual(card.organisations, sorted([[x] for x in orgs]))

    def test_update_org_complex(self):
        card = create_test_card()
        org = ["org.", "dep.", "office"]
        data = {"Organisation": [org]}
        data = to_yaml(data)
        card.update(data)
        self.assertListEqual(card.organisations, [org])

    def test_org_simple_to_yaml(self):
        card = create_test_card()
        card._add_organisation("Foo")

        data = YAML().load(card.to_yaml())

        self.assertEqual(data["Organisation"], "Foo")

    def test_update_categories_simple(self):
        card = create_test_card()
        data = {"Categories": "foo"}
        data = to_yaml(data)
        card.update(data)
        self.assertListEqual(card.categories, ["foo"])

    def test_update_categories_multi(self):
        card = create_test_card()
        cat = ["foo", "bar", "baz"]
        data = {"Categories": cat}
        data = to_yaml(data)
        card.update(data)
        self.assertListEqual(card.categories, cat)

    def test_update_bday_date(self):
        card = create_test_card()
        data = {"Birthday": "2000-01-01"}
        data = to_yaml(data)
        card.update(data)
        self.assertEqual(card.birthday, self._date)

    def test_update_bday_without_year(self):
        card = create_test_card(version="4.0")
        data = {"Birthday": "--01-01"}
        data = to_yaml(data)
        card.update(data)
        self.assertEqual(card.birthday, self._no_year)

    def test_update_bday_with_text(self):
        card = create_test_card(version="4.0")
        data = {"Birthday": "text= some day maybe"}
        data = to_yaml(data)
        card.update(data)
        self.assertEqual(card.birthday, "some day maybe")

    def test_update_bday_with_date_and_time(self):
        card = create_test_card()
        data = {"Birthday": "2013-04-02T13:14:15"}
        data = to_yaml(data)
        card.update(data)
        self.assertEqual(card.birthday, self._datetime)

    def test_update_anniversary(self):
        card = create_test_card()
        data = {"Anniversary": "2000-01-01"}
        data = to_yaml(data)
        card.update(data)
        self.assertEqual(card.anniversary, self._date)

    def test_update_anniversary_without_year(self):
        card = create_test_card(version="4.0")
        data = {"Anniversary": "--01-01"}
        data = to_yaml(data)
        card.update(data)
        self.assertEqual(card.anniversary, self._no_year)

    def test_update_anniversary_with_text(self):
        card = create_test_card(version="4.0")
        data = {"Anniversary": "text= some day maybe"}
        data = to_yaml(data)
        card.update(data)
        self.assertEqual(card.anniversary, "some day maybe")

    def test_update_anniversary_with_date_and_time(self):
        card = create_test_card()
        data = {"Anniversary": "2013-04-02T13:14:15"}
        data = to_yaml(data)
        card.update(data)
        self.assertEqual(card.anniversary, self._datetime)

    def test_update_name_simple(self):
        card = create_test_card()
        data = {"First name": "first", "Last name": "last"}
        data = to_yaml(data)
        card.update(data)
        self.assertEqual(card.get_first_name_last_name(), "first last")

    def test_update_fn(self):
        card = create_test_card()
        fn = "me myself and i"
        data = {"Formatted name": fn}
        data = to_yaml(data)
        card.update(data)
        self.assertEqual(card.formatted_name, fn)

    def test_update_kind(self):
        card = create_test_card(version="4.0")
        self.assertEqual(card.kind, "individual")
        data = {"Kind": "org"}
        data = to_yaml(data)
        card.update(data)
        self.assertEqual(card.kind, "org")

    def test_update_kind_on_3_0_card(self):
        card = create_test_card()
        self.assertEqual(card.kind, "individual")
        data = {"Kind": "org"}
        data = to_yaml(data)
        card.update(data)
        self.assertEqual(card.kind, "org")

    def test_update_with_bad_kind_field_fails(self):
        card = create_test_card(version="4.0")
        self.assertEqual(card.kind, "individual")
        data = to_yaml({"Kind": "foo"})
        with self.assertRaises(ValueError):
            card.update(data)
        self.assertEqual(card.kind, "individual")

    def test_parse_field(self):
        """Test round-trip of a field to/from YAML"""
        card = create_test_card()
        data = "First name: Nobody\n"
        data += "\n".join(khard.helpers.convert_to_yaml("Note", "foobar", 0, 5, True))
        card.update(data)
        self.assertListEqual(card.notes, ["foobar"])

    def test_parse_field_with_colon(self):
        """Test round-trip of a field containing ': ' to/from YAML"""
        card = create_test_card()
        data = "First name: Nobody\n"
        data += "\n".join(khard.helpers.convert_to_yaml("Note", "foo: bar", 0, 5, True))
        card.update(data)
        self.assertListEqual(card.notes, ["foo: bar"])

    def test_vcard_round_trip(self):
        """Test a VCARD can be converted to YAML and back unchanged"""
        card = create_test_card()
        card._add_organisation("ACME, Inc")
        card._add_note("foo: bar")
        card2 = copy.copy(card)
        yaml = card.to_yaml()
        card.update(yaml)
        self.assertEqual(card.vcard.serialize(), card2.vcard.serialize())
