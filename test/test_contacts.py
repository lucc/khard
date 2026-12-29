"""Tests for the Contact class from the contacts module."""

# pylint: disable=missing-docstring

import base64
import datetime
import unittest
from unittest import mock

from khard.contacts import Contact, multi_property_key

from .helpers import TmpAbook


class ContactFormatDateObject(unittest.TestCase):
    def test_format_date_object_will_not_touch_strings(self):
        expected = "untouched string"
        actual = Contact._format_date_object(expected, False)
        self.assertEqual(actual, expected)

    def test_format_date_object_with_simple_date_object(self):
        d = datetime.datetime(2018, 2, 13)
        actual = Contact._format_date_object(d, False)
        self.assertEqual(actual, "2018-02-13")

    def test_format_date_object_with_simple_datetime_object(self):
        d = datetime.datetime(2018, 2, 13, 0, 38, 31)
        with mock.patch("time.timezone", -7200):
            actual = Contact._format_date_object(d, False)
        self.assertEqual(actual, "2018-02-13T00:38:31+02:00")

    def test_format_date_object_with_date_1900(self):
        d = datetime.datetime(1900, 2, 13)
        actual = Contact._format_date_object(d, False)
        self.assertEqual(actual, "--02-13")


class AltIds(unittest.TestCase):
    def test_altids_are_read(self):
        card = Contact.from_file(None, "test/fixture/vcards/altid.vcf")
        expected = "one representation"
        self.assertEqual(expected, card.get_first_name_last_name())


class Photo(unittest.TestCase):
    """Tests related to the PHOTO property of vCards"""

    PNG_HEADER = b"\x89PNG\r\n\x1a\n"

    def test_parsing_base64_ecoded_photo_vcard_v3(self):
        c = Contact.from_file(None, "test/fixture/vcards/photov3.vcf")
        self.assertEqual(c.vcard.photo.value[:8], self.PNG_HEADER)

    def test_parsing_base64_ecoded_photo_vcard_v4(self):
        c = Contact.from_file(None, "test/fixture/vcards/photov4.vcf")
        uri_stuff, data = c.vcard.photo.value.split(",")
        self.assertEqual(uri_stuff, "data:image/png;base64")
        data = base64.decodebytes(data.encode())
        self.assertEqual(data[:8], self.PNG_HEADER)


class MultiPropertyKey(unittest.TestCase):
    """Test for the multi_property_key helper function"""

    def test_strings_are_in_the_first_sort_group(self) -> None:
        group, _key = multi_property_key("some string")
        self.assertEqual(group, 0)

    def test_dicts_are_in_the_second_sort_group(self) -> None:
        group, _key = multi_property_key({"some": "dict"})
        self.assertEqual(group, 1)

    def test_strings_are_their_own_keys(self) -> None:
        _group, key = multi_property_key("some string")
        self.assertEqual(key, "some string")

    def test_dicts_are_keyed_by_the_first_key(self) -> None:
        _group, key = multi_property_key({"some": "dict", "more": "stuff"})
        self.assertEqual(key, "some")

    def test_all_strings_are_sorted_before_dicts(self) -> None:
        my_list = ["a", {"c": "d"}, "e", {"f": "g"}]
        my_list.sort(key=multi_property_key)  # type: ignore[arg-type]
        self.assertEqual(my_list, ["a", "e", {"c": "d"}, {"f": "g"}])


class FromVcards(unittest.TestCase):
    """Tests for importing contacts from vcard formatted input."""

    def test_single_vcard_keeps_uid_and_version(self):
        with TmpAbook([]) as abook:
            contacts = Contact.from_vcards(abook, """BEGIN:VCARD
VERSION:4.0
FN:Jane Doe
N:Doe;Jane;;;
UID:jane-uid
EMAIL;TYPE=home:jane@example.com
END:VCARD
""", version="3.0")
        self.assertEqual(len(contacts), 1)
        contact = contacts[0]
        self.assertEqual(contact.formatted_name, "Jane Doe")
        self.assertEqual(contact.uid, "jane-uid")
        # the imported version wins over the preferred version
        self.assertEqual(contact.version, "4.0")
        self.assertEqual(contact.emails, {"home": ["jane@example.com"]})
        self.assertTrue(contact.filename.endswith("/jane-uid.vcf"))

    def test_several_vcards_and_missing_uid_and_version(self):
        with TmpAbook([]) as abook:
            contacts = Contact.from_vcards(abook, """BEGIN:VCARD
FN:First Contact
END:VCARD
BEGIN:VCARD
VERSION:3.0
FN:Second Contact
UID:second-uid
END:VCARD
""", version="4.0")
        self.assertEqual([c.formatted_name for c in contacts],
                         ["First Contact", "Second Contact"])
        # a missing UID is generated and used as the file name, a missing
        # version falls back to the preferred version
        self.assertTrue(contacts[0].uid)
        self.assertTrue(
            contacts[0].filename.endswith("/" + contacts[0].uid + ".vcf"))
        self.assertEqual(contacts[0].version, "4.0")
        self.assertEqual(contacts[1].version, "3.0")

    def test_organisation_only_vcard_gets_formatted_name(self):
        with TmpAbook([]) as abook:
            contacts = Contact.from_vcards(abook, """BEGIN:VCARD
VERSION:3.0
ORG:ACME Inc.
END:VCARD
""")
        self.assertEqual(contacts[0].formatted_name, "ACME Inc.")

    def test_invalid_input_is_rejected(self):
        cases = [
            "",
            "   \n",
            "this is not a vcard\n",
            "BEGIN:VCALENDAR\nVERSION:2.0\nEND:VCALENDAR\n",
            # neither a name nor an organisation
            "BEGIN:VCARD\nVERSION:4.0\nEMAIL:a@example.com\nEND:VCARD\n",
            # the UID must not escape the address book directory
            "BEGIN:VCARD\nVERSION:4.0\nFN:Evil\nUID:../evil\nEND:VCARD\n",
            # duplicate UID inside one import
            "BEGIN:VCARD\nVERSION:4.0\nFN:One\nUID:same\nEND:VCARD\n"
            "BEGIN:VCARD\nVERSION:4.0\nFN:Two\nUID:same\nEND:VCARD\n",
        ]
        with TmpAbook([]) as abook:
            for data in cases:
                with self.subTest(data=data):
                    with self.assertRaises(ValueError):
                        Contact.from_vcards(abook, data)
