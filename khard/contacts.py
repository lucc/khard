"""Classes and logic to handle vCards in khard.

This module explicitly supports the vCard specifications version 3.0 and 4.0
which can be found here:
- version 3.0: https://tools.ietf.org/html/rfc2426
- version 4.0: https://tools.ietf.org/html/rfc6350

For further details about the application and device values for the kind
field see:
- application: https://tools.ietf.org/html/rfc6473
- device: https://tools.ietf.org/html/rfc6869
"""

import contextlib
import copy
import datetime
import io
import locale
import logging
import os
import re
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from typing import IO, Any, Literal, TypeVar, overload

import vobject
from ruamel import yaml
from ruamel.yaml import YAML
from ruamel.yaml.scalarstring import LiteralScalarString, walk_tree

from khard.exceptions import Cancelled

from . import (
    address_book,  # pylint: disable=unused-import # for type checking
    helpers,
)
from .helpers.typing import (
    DEFAULT_YEAR,
    Date,
    PostAddress,
    StrList,
    convert_to_vcard,
    list_to_string,
    string_to_date,
    string_to_list,
)
from .query import AnyQuery, Query

logger = logging.getLogger(__name__)
T = TypeVar("T")
LabeledStrs = list[str | dict[str, str]]


@overload
def multi_property_key(item: str) -> tuple[Literal[0], str]: ...
@overload
def multi_property_key(item: dict[T, Any]) -> tuple[Literal[1], T]: ...
@overload
def multi_property_key(item: str | dict[T, Any]) -> tuple[Literal[0, 1], T | str]: ...
def multi_property_key(item: str | dict[T, Any]) -> tuple[Literal[0, 1], T | str]:
    """Key function to pass to sorted(), allowing sorting of dicts with lists
    and strings. Dicts will be sorted by their label, after other types.

    :param item: member of the list being sorted
    :type item: a dict with a single entry or any sortable type
    :returns: a pair, the first item is int(isinstance(item, dict).
        The second is either the key from the dict or the unchanged item if it
        is not a dict.
    """
    if isinstance(item, dict):
        return (1, next(iter(item)))
    return (0, item)


class VCardWrapper:
    """Wrapper class around a vobject.vCard object.

    This class can wrap a single vCard and presents its data in a manner
    suitable for khard.  Additionally some details of the vCard specifications
    in RFC 2426 (version 3.0) and RFC 6350 (version 4.0) that are not enforced
    by the vobject library are enforced here.
    """

    _default_version = "3.0"
    _supported_versions = ("3.0", "4.0")
    _default_kind = "individual"
    # FIXME we support group for the kind attribute but we do not support
    # member attributes in any way.
    _supported_kinds = ("individual", "group", "org", "location",
                        "application", "device")

    # vcard v3.0 supports the following type values
    phone_types_v3 = ("bbs", "car", "cell", "fax", "home", "isdn", "msg",
                      "modem", "pager", "pcs", "video", "voice", "work")
    email_types_v3 = ("home", "internet", "work", "x400")
    address_types_v3 = ("dom", "intl", "home", "parcel", "postal", "work")
    # vcard v4.0 supports the following type values
    phone_types_v4 = ("text", "voice", "fax", "cell", "video", "pager",
                      "textphone", "home", "work")
    email_types_v4 = ("home", "internet", "work")
    address_types_v4 = ("home", "work")

    def __init__(self, vcard: vobject.base.Component,
                 version: str | None = None) -> None:
        """Initialize the wrapper around the given vcard.

        :param vcard: the vCard to wrap
        :param version: the version of the RFC to use (if the card has none)
        """
        self.vcard = vcard
        if not self.version:
            version = version or self._default_version
            logger.warning("Wrapping unversioned vCard object, setting "
                           "version to %s.", version)
            self.version = version
        elif self.version not in self._supported_versions:
            logger.warning("Wrapping vCard with unsupported version %s, this "
                           "might change any incompatible attributes.",
                           self.version)

    def __str__(self) -> str:
        return self.formatted_name

    @overload
    def get_first(self, property: Literal["n"]) -> vobject.vcard.Name | None: ...
    @overload
    def get_first(self, property: Literal["adr"]) -> vobject.vcard.Address | None: ...
    @overload
    def get_first(self, property: str) -> str | None: ...
    def get_first(self, property: str) -> None | str | vobject.vcard.Name | vobject.vcard.Address:
        """Get a property from the underlying vCard.

        This method should only be called for properties with cardinality \\*1
        (zero or one).  Otherwise only the first value will be returned. If the
        property is not present None will be retuned.

        The type annotation for the return value is str but this is not
        enforced so it is up to the caller to make sure to only call this
        method for properties where the underlying vobject library returns a
        str.

        :param property: the field value to get
        :returns: the property value or None
        """
        try:
            return getattr(self.vcard, property).value
        except AttributeError:
            return None

    def get_all(self, name: str) -> list:
        """Get all values of the given vCard property.

        It does not matter what the individual vcard properties store as their
        value.  This function returns them untouched inside an aggregating
        list.

        If the property is part of a group containing exactly two items, with
        exactly one ABLABEL. the property will be prefixed with that ABLABEL.

        :param name: the name of the property (should be UPPER case)
        :returns: the values from all occurrences of the named property
        """
        try:
            values = getattr(self.vcard, f"{name.lower()}_list")
        except AttributeError:
            return []
        values = [{label: item.value} if (label := self._get_ablabel(item))
                  else item.value for item in values]
        return sorted(values, key=multi_property_key)

    def _delete_vcard_object(self, name: str) -> None:
        """Delete all fields with the given name from the underlying vCard.

        If a field that will be deleted is in a group with an X-ABLABEL field,
        that X-ABLABEL field will also be deleted.  These fields are commonly
        added by the Apple address book to attach custom labels to some fields.

        :param name: the name of the fields to delete
        """
        # first collect all vcard items, which should be removed
        to_be_removed = []
        for child in self.vcard.getChildren():
            if child.name == name:
                if child.group:
                    for label in self.vcard.getChildren():
                        if label.name == "X-ABLABEL" and \
                                label.group == child.group:
                            to_be_removed.append(label)
                to_be_removed.append(child)
        # then delete them one by one
        for item in to_be_removed:
            self.vcard.remove(item)

    @staticmethod
    def _parse_type_value(types: Sequence[str], supported_types: Sequence[str]
                          ) -> tuple[list[str], list[str], int]:
        """Parse type value of phone numbers, email and post addresses.

        :param types: list of type values
        :param supported_types: all allowed standard types
        :returns: tuple of standard and custom types and pref integer
        """
        custom_types = []
        standard_types = []
        pref = 0
        for type in types:
            type = type.strip()
            if type:
                if type.lower() in supported_types:
                    standard_types.append(type)
                elif type.lower() == "pref":
                    pref += 1
                elif re.match(r"^pref=\d{1,2}$", type.lower()):
                    pref += int(type.split("=")[1])
                else:
                    if type.lower().startswith("x-"):
                        custom_types.append(type[2:])
                        standard_types.append(type)
                    else:
                        custom_types.append(type)
                        standard_types.append("X-{}".format(type))
        return (standard_types, custom_types, pref)

    def _get_types_for_vcard_object(self, object: vobject.base.ContentLine,
                                    default_type: str) -> list[str]:
        """get list of types for phone number, email or post address

        :param object: vcard class object
        :param default_type: use if the object contains no type
        :returns: list of type labels
        """
        type_list = []
        # try to find label group for custom value type
        if object.group:
            for label in self.vcard.getChildren():
                if label.name == "X-ABLABEL" and label.group == object.group:
                    custom_type = label.value.strip()
                    if custom_type:
                        type_list.append(custom_type)
        # then load type from params dict
        standard_types = object.params.get("TYPE")
        if standard_types is not None:
            if not isinstance(standard_types, list):
                standard_types = [standard_types]
            for type in standard_types:
                type = type.strip()
                if type and type.lower() != "pref":
                    if not type.lower().startswith("x-"):
                        type_list.append(type)
                    elif type[2:].lower() not in [x.lower()
                                                  for x in type_list]:
                        # add x-custom type in case it's not already added by
                        # custom label for loop above but strip x- before
                        type_list.append(type[2:])
        # try to get pref parameter from vcard version 4.0
        try:
            type_list.append("pref={}".format(
                int(object.params.get("PREF")[0])))
        except (IndexError, TypeError, ValueError):
            # else try to determine, if type params contain pref attribute
            try:
                for type in object.params.get("TYPE"):
                    if type.lower() == "pref" and "pref" not in type_list:
                        type_list.append("pref")
            except TypeError:
                pass
        # return type_list or default type
        if type_list:
            return type_list
        return [default_type]

    @property
    def version(self) -> str | None:
        return self.get_first("version")

    @version.setter
    def version(self, value: str) -> None:
        if value not in self._supported_versions:
            logger.warning("Setting vcard version to unsupported version %s",
                           value)
        # All vCards should only always have one version, this is a requirement
        # for version 4 but also makes sense for all other versions.
        self._delete_vcard_object("VERSION")
        version = self.vcard.add("version")
        version.value = convert_to_vcard("version", value, str)

    @property
    def uid(self) -> str | None:
        return self.get_first("uid")

    @uid.setter
    def uid(self, value: str) -> None:
        # All vCards should only always have one UID, this is a requirement
        # for version 4 but also makes sense for all other versions.
        self._delete_vcard_object("UID")
        uid = self.vcard.add('uid')
        uid.value = convert_to_vcard("uid", value, str)

    def _update_revision(self) -> None:
        """Generate a new REV field for the vCard, replace any existing

        All vCards should only always have one revision, this is a
        requirement for version 4 but also makes sense for all other
        versions.
        """
        self._delete_vcard_object("REV")
        rev = self.vcard.add('rev')
        rev.value = datetime.datetime.now().strftime("%Y%m%dT%H%M%SZ")

    @property
    def birthday(self) -> Date | None:
        """Return the birthday as a datetime object or a string depending on
        whether it is of type text or not.  If no birthday is present in the
        vcard None is returned.

        :returns: contacts birthday or None if not available
        """
        # vcard 4.0 could contain a single text value
        try:
            if self.vcard.bday.params.get("VALUE")[0] == "text":
                return self.vcard.bday.value
        except (AttributeError, IndexError, TypeError):
            pass
        # else try to convert to a datetime object
        try:
            return string_to_date(self.vcard.bday.value)
        except (AttributeError, ValueError):
            pass
        return None

    @birthday.setter
    def birthday(self, date: Date) -> None:
        """Store the given date as BDAY in the vcard.

        :param date: the new date to store as birthday
        """
        value, text = self._prepare_birthday_value(date)
        if value is None:
            logger.warning('Failed to set anniversary to %s', date)
            return
        bday = self.vcard.add('bday')
        bday.value = value
        if text:
            bday.params['VALUE'] = ['text']

    @property
    def anniversary(self) -> Date | None:
        """
        :returns: contacts anniversary or None if not available
        """
        # vcard 4.0 could contain a single text value
        try:
            if self.vcard.anniversary.params.get("VALUE")[0] == "text":
                return self.vcard.anniversary.value
        except (AttributeError, IndexError, TypeError):
            pass
        # else try to convert to a datetime object
        try:
            return string_to_date(self.vcard.anniversary.value)
        except (AttributeError, ValueError):
            # vcard 3.0: x-anniversary (private object)
            try:
                return string_to_date(self.vcard.x_anniversary.value)
            except (AttributeError, ValueError):
                pass
        return None

    @anniversary.setter
    def anniversary(self, date: Date) -> None:
        value, text = self._prepare_birthday_value(date)
        if value is None:
            logger.warning('Failed to set anniversary to %s', date)
            return
        if text:
            anniversary = self.vcard.add('anniversary')
            anniversary.params['VALUE'] = ['text']
            anniversary.value = value
        elif self.version == "4.0":
            self.vcard.add('ANNIVERSARY').value = value
        else:
            self.vcard.add('X-ANNIVERSARY').value = value

    def _get_ablabel(self, item: vobject.base.ContentLine) -> str:
        """Get an ABLABEL for a specified item in the vCard.
        Will return the ABLABEL only if the item is part of a group with
        exactly two items, exactly one of which is an ABLABEL.

        :param item: the item to be labelled
        :returns: the ABLABEL in the circumstances above or an empty string
        """
        label = ""
        if item.group:
            count = 0
            for child in self.vcard.getChildren():
                if child.group and child.group == item.group:
                    count += 1
                    if child.name == "X-ABLABEL":
                        if label == "":
                            label = child.value
                        else:
                            return ""
            if count != 2:
                label = ""
        return label

    def _get_new_group(self, group_type: str = "") -> str:
        """Get an unused group name for adding new groups. Uses the form
        item123 or itemgroup_type123 if a grouptype is specified.

        :param group_type: (Optional) a string to add between "item" and
            the number
        :returns: the name of the first unused group of the specified form
        """
        counter = 1
        while True:
            group_name = "item{}{}".format(group_type, counter)
            for child in self.vcard.getChildren():
                if child.group and child.group == group_name:
                    counter += 1
                    break
            else:
                return group_name

    def _add_labelled_property(
            self, property: str, value: StrList, label: str | None = None,
            name_groups: bool = False,
            allowed_object_type: None | type[str] | type[list] = str) -> None:
        """Add an object to the VCARD. If a label is given it will be added to
        a group with an ABLABEL.

        :param property: type of object to add to the VCARD.
        :param value: Contents of the object to add.
        :param label: an optional label to add to the property
        :param name_groups: (Optional) If True, use the property in the
            group name for labelled objects.
        :param allowed_object_type: (Optional) set the accepted return type
            for vcard attribute
        """
        obj = self.vcard.add(property)
        obj.value = convert_to_vcard(property, value, allowed_object_type)
        if label:
            group_name = self._get_new_group(property if name_groups else "")
            obj.group = group_name
            ablabel_obj = self.vcard.add('X-ABLABEL')
            ablabel_obj.group = group_name
            ablabel_obj.value = label

    def _prepare_birthday_value(self, date: Date) -> tuple[str | None,
                                                           bool]:
        """Prepare a value to be stored in a BDAY or ANNIVERSARY attribute.

        :param date: the date like value to be stored
        :returns: the object to set as the .value for the attribute and whether
            it should be stored as plain text
        """
        if isinstance(date, str):
            if self.version == "4.0":
                return date.strip(), True
            return None, False
        tz = date.tzname()
        if date.year == DEFAULT_YEAR and date.month != 0 and date.day != 0 \
                and date.hour == 0 and date.minute == 0 and date.second == 0 \
                and self.version == "4.0":
            fmt = '--%m%d'
        elif tz and tz[3:]:
            if self.version == "4.0":
                fmt = "%Y%m%dT%H%M%S{}".format(tz[3:])
            else:
                fmt = "%FT%T{}".format(tz[3:])
        elif date.hour != 0 or date.minute != 0 or date.second != 0:
            if self.version == "4.0":
                fmt = "%Y%m%dT%H%M%SZ"
            else:
                fmt = "%FT%TZ"
        else:
            if self.version == "4.0":
                fmt = "%Y%m%d"
            else:
                fmt = "%F"
        return date.strftime(fmt), False

    @property
    def kind(self) -> str:
        return self.get_first(self._kind_attribute_name().lower()) or self._default_kind

    @kind.setter
    def kind(self, value: str) -> None:
        if value == "":
            self._delete_vcard_object(self._kind_attribute_name().lower())
            return
        value = value.lower()
        if not any(k.startswith(value) for k in self._supported_kinds):
            raise ValueError(f"Bad value for kind attribute: {value}")
        self.vcard.add(self._kind_attribute_name()).value = value

    def _kind_attribute_name(self) -> str:
        return "{}KIND".format("" if self.version == "4.0" else "X-")

    @property
    def formatted_name(self) -> str:
        fn = self.get_first("fn")
        if fn:
            return fn
        self.formatted_name = ""
        return self.get_first("fn") or ""

    @formatted_name.setter
    def formatted_name(self, value: str) -> None:
        # TODO cardinality 1*
        """Set the FN field to the new value.

        All previously existing FN fields are deleted.  Version 4 of the specs
        requires the vCard to only have one FN field.  For other versions we
        enforce this equally.

        :param value: the new formatted name
        """
        self._delete_vcard_object("FN")
        if value:
            final = convert_to_vcard("FN", value, str)
        elif self._get_first_names() or self._get_last_names():
            # autofill the FN field from the N field
            names = [self._get_name_prefixes(), self._get_first_names(),
                     self._get_last_names(), self._get_name_suffixes()]
            names = [x for x in names if x]
            final = list_to_string(names, " ")
        else:  # add an empty FN
            final = ""
        self.vcard.add("FN").value = final

    def _get_names_part(self, part: str) -> list[str]:
        """Get some part of the "N" entry in the vCard as a list

        :param part: the name to get e.g. "prefix" or "given"
        :returns: a list of entries for this name part
        """
        try:
            the_list = getattr(self.vcard.n.value, part)
        except AttributeError:
            return []
        # check if list only contains empty strings
        if not ''.join(the_list):
            return []
        return the_list if isinstance(the_list, list) else [the_list]

    def _get_name_prefixes(self) -> list[str]:
        return self._get_names_part("prefix")

    def _get_first_names(self) -> list[str]:
        return self._get_names_part("given")

    def _get_additional_names(self) -> list[str]:
        return self._get_names_part("additional")

    def _get_last_names(self) -> list[str]:
        return self._get_names_part("family")

    def _get_name_suffixes(self) -> list[str]:
        return self._get_names_part("suffix")

    def get_first_name_last_name(self) -> str:
        """Compute the full name of the contact by joining first, additional
        and last names together
        """
        names = self._get_first_names() + self._get_additional_names() + \
            self._get_last_names()
        if names:
            return list_to_string(names, " ")
        return self.formatted_name

    def get_last_name_first_name(self) -> str:
        """Compute the full name of the contact by joining the last names and
        then after a comma the first and additional names together
        """
        last_names: list[str] = []
        if self._get_last_names():
            last_names += self._get_last_names()
        first_and_additional_names = self._get_first_names() + \
            self._get_additional_names()
        if last_names and first_and_additional_names:
            return "{}, {}".format(
                list_to_string(last_names, " "),
                list_to_string(first_and_additional_names, " "))
        if last_names:
            return list_to_string(last_names, " ")
        if first_and_additional_names:
            return list_to_string(first_and_additional_names, " ")
        return self.formatted_name

    @property
    def first_name(self) -> str | None:
        if parts := self._get_first_names():
            return list_to_string(parts, " ")
        return None

    @property
    def last_name(self) -> str | None:
        if parts := self._get_last_names():
            return list_to_string(parts, " ")
        return None

    def _add_name(self, prefix: StrList, first_name: StrList,
                  additional_name: StrList, last_name: StrList,
                  suffix: StrList) -> None:
        """Add an N entry to the vCard. No old entries are affected.

        :param prefix:
        :param first_name:
        :param additional_name:
        :param last_name:
        :param suffix:
        """
        name_obj = self.vcard.add('n')
        name_obj.value = vobject.vcard.Name(
            prefix=convert_to_vcard("name prefix", prefix, None),
            given=convert_to_vcard("first name", first_name, None),
            additional=convert_to_vcard("additional name", additional_name, None),
            family=convert_to_vcard("last name", last_name, None),
            suffix=convert_to_vcard("name suffix", suffix, None))

    @property
    def organisations(self) -> list[list[str] | dict[str, list[str]]]:
        """
        :returns: list of organisations, sorted alphabetically
        """
        return self.get_all("org")

    def _add_organisation(self, organisation: StrList, label: str | None = None) -> None:
        """Add one ORG entry to the underlying vcard

        :param organisation: the value to add
        :param label: an optional label to add
        """
        self._add_labelled_property("org", organisation, label, True, list)
        # check if fn attribute is already present
        if not self.vcard.getChildValue("fn") and self.organisations:
            # if not, set fn to organisation name
            first_org = self.organisations[0]
            if isinstance(first_org, dict):
                first_org = list(first_org.values())[0]
            org_value = list_to_string(first_org, ", ")
            self.formatted_name = org_value.replace("\n", " ").replace("\\",
                                                                       "")
            showas_obj = self.vcard.add('x-abshowas')
            showas_obj.value = "COMPANY"

    @property
    def titles(self) -> LabeledStrs:
        return self.get_all("title")

    def _add_title(self, title: str, label: str | None = None) -> None:
        self._add_labelled_property("title", title, label, True)

    @property
    def roles(self) -> LabeledStrs:
        return self.get_all("role")

    def _add_role(self, role: str, label: str | None = None) -> None:
        self._add_labelled_property("role", role, label, True)

    @property
    def nicknames(self) -> LabeledStrs:
        return self.get_all("nickname")

    def _add_nickname(self, nickname: str, label: str | None = None) -> None:
        self._add_labelled_property("nickname", nickname, label, True)

    @property
    def notes(self) -> LabeledStrs:
        return self.get_all("note")

    def _add_note(self, note: str, label: str | None = None) -> None:
        self._add_labelled_property("note", note, label, True)

    @property
    def webpages(self) -> LabeledStrs:
        return self.get_all("url")

    def _add_webpage(self, webpage: str, label: str | None = None) -> None:
        self._add_labelled_property("url", webpage, label, True)

    @property
    def categories(self) -> list[str] | list[list[str]]:
        category_list = self.get_all("categories")
        if not category_list:
            return category_list
        category_list = [value if isinstance(value, list) else [value] for
            value in category_list]
        if len(category_list) == 1:
            return category_list[0]
        return sorted(category_list)

    def _add_category(self, categories: list[str]) -> None:
        """Add categories to the vCard

        :param categories:
        """
        categories_obj = self.vcard.add('categories')
        categories_obj.value = convert_to_vcard("category", categories, list)

    @property
    def phone_numbers(self) -> dict[str, list[str]]:
        """
        :returns: dict of type and phone number list
        """
        phone_dict: dict[str, list[str]] = {}
        for child in self.vcard.getChildren():
            if child.name == "TEL":
                # phone types
                type = list_to_string(
                    self._get_types_for_vcard_object(child, "voice"), ", ")
                if type not in phone_dict:
                    phone_dict[type] = []
                # phone value
                #
                # vcard version 4.0 allows URI scheme "tel" in phone attribute value
                # Doc: https://tools.ietf.org/html/rfc6350#section-6.4.1
                # example: TEL;VALUE=uri;PREF=1;TYPE="voice,home":tel:+1-555-555-5555;ext=5555
                if child.value.lower().startswith("tel:"):
                    # cut off the "tel:" uri prefix
                    phone_dict[type].append(child.value[4:])
                else:
                    # free text field
                    phone_dict[type].append(child.value)
        # sort phone number lists
        for number_list in phone_dict.values():
            number_list.sort()
        return phone_dict

    def _add_phone_number(self, type: str, number: str) -> None:
        standard_types, custom_types, pref = self._parse_type_value(
            string_to_list(type, ","), self.phone_types_v4 if
            self.version == "4.0" else self.phone_types_v3)
        if not standard_types and not custom_types and pref == 0:
            raise ValueError(f"Label for phone number {number} is missing.")
        if len(custom_types) > 1:
            raise ValueError(f"Phone number {number} got more than one "
                             "custom label: " +
                             list_to_string(custom_types, ", "))
        phone_obj = self.vcard.add('tel')
        if self.version == "4.0":
            phone_obj.value = "tel:{}".format(
                convert_to_vcard("phone number", number, str))
            phone_obj.params['VALUE'] = ["uri"]
            if pref > 0:
                phone_obj.params['PREF'] = str(pref)
        else:
            phone_obj.value = convert_to_vcard("phone number", number, str)
            if pref > 0:
                standard_types.append("pref")
        if standard_types:
            phone_obj.params['TYPE'] = standard_types
        if custom_types:
            custom_label_count = 0
            for label in self.vcard.getChildren():
                if label.name == "X-ABLABEL" and label.group.startswith(
                        "itemtel"):
                    custom_label_count += 1
            group_name = "itemtel{}".format(custom_label_count + 1)
            phone_obj.group = group_name
            label_obj = self.vcard.add('x-ablabel')
            label_obj.group = group_name
            label_obj.value = custom_types[0]

    @property
    def emails(self) -> dict[str, list[str]]:
        """
        :returns: dict of type and email address list
        """
        email_dict: dict[str, list[str]] = {}
        try:
            emails = self.vcard.email_list
        except AttributeError:
            return {}
        for child in emails:
            type = list_to_string(
                self._get_types_for_vcard_object(child, "internet"), ", ")
            if type not in email_dict:
                email_dict[type] = []
            email_dict[type].append(child.value)
        # sort email address lists
        for email_list in email_dict.values():
            email_list.sort()
        return email_dict

    def add_email(self, type: str, address: str) -> None:
        standard_types, custom_types, pref = self._parse_type_value(
            string_to_list(type, ","), self.email_types_v4 if
            self.version == "4.0" else self.email_types_v3)
        if not standard_types and not custom_types and pref == 0:
            raise ValueError(f"Label for email address {address} is missing.")
        if len(custom_types) > 1:
            raise ValueError(f"Email address {address} got more "
                             "than one custom label: " +
                             list_to_string(custom_types, ", "))
        email_obj = self.vcard.add('email')
        email_obj.value = convert_to_vcard("email address", address, str)
        if self.version == "4.0":
            if pref > 0:
                email_obj.params['PREF'] = str(pref)
        else:
            if pref > 0:
                standard_types.append("pref")
        if standard_types:
            email_obj.params['TYPE'] = standard_types
        if custom_types:
            custom_label_count = 0
            for label in self.vcard.getChildren():
                if label.name == "X-ABLABEL" and label.group.startswith(
                        "itememail"):
                    custom_label_count += 1
            group_name = "itememail{}".format(custom_label_count + 1)
            email_obj.group = group_name
            label_obj = self.vcard.add('x-ablabel')
            label_obj.group = group_name
            label_obj.value = custom_types[0]

    @property
    def impps(self) -> dict[str, list[str]]:
        """
        :returns: dict of type and instant message handle list
        """
        impp_dict: dict[str, list[str]] = {}
        try:
            impp = self.vcard.impp_list
        except AttributeError:
            return {}
        for child in impp:
            try:
                type, value = child.value.split(":", maxsplit=1)
            except ValueError:
                continue
            try:
                pref = int(child.params.get("PREF")[0])
                type += f", pref={pref}"
            except (IndexError, TypeError, ValueError):
                pass
            if type not in impp_dict:
                impp_dict[type] = []
            impp_dict[type].append(value)
        # sort impp handles lists
        for impp_list in impp_dict.values():
            impp_list.sort()
        return impp_dict

    def _add_impp(self, type: str, handle: str) -> None:
        _, types, pref = self._parse_type_value(string_to_list(type, ","), [])
        if not types:
            raise ValueError(f"Type for impp handle {handle} is missing.")
        for type in types:
            if ":" in type:
                raise ValueError(f"Impp type \"{type}\" must not contain a colon.")
            impp_obj = self.vcard.add('impp')
            handle = convert_to_vcard("impp handle", handle, str)
            impp_obj.value = f"{type}:{handle}"
            if pref > 0:
                impp_obj.params['PREF'] = str(pref)

    @property
    def post_addresses(self) -> dict[str, list[PostAddress]]:
        """
        :returns: dict of type and post address list
        """
        post_adr_dict: dict[str, list[PostAddress]] = {}
        try:
            addresses = self.vcard.adr_list
        except AttributeError:
            return {}
        for child in addresses:
            type = list_to_string(self._get_types_for_vcard_object(
                child, "home"), ", ")
            if type not in post_adr_dict:
                post_adr_dict[type] = []
            post_adr_dict[type].append({"box": child.value.box,
                                        "extended": child.value.extended,
                                        "street": child.value.street,
                                        "code": child.value.code,
                                        "city": child.value.city,
                                        "region": child.value.region,
                                        "country": child.value.country})
        # sort post address lists
        for post_adr_list in post_adr_dict.values():
            post_adr_list.sort(key=lambda x: (
                list_to_string(x['city'], " ").lower(),
                list_to_string(x['street'], " ").lower()))
        return post_adr_dict

    def get_formatted_post_addresses(self) -> dict[str, list[str]]:
        formatted_post_adr_dict: dict[str, list[str]] = {}
        for type, post_adr_list in self.post_addresses.items():
            formatted_post_adr_dict[type] = []
            for post_adr in post_adr_list:
                def get(name: str) -> str:
                    return list_to_string(post_adr.get(name, ""), " ")

                # remove empty fields to avoid empty lines
                for x in list(post_adr.keys()):
                    if post_adr.get(x) == "":
                        del post_adr[x]

                strings = []
                if "street" in post_adr:
                    strings.append(list_to_string(
                        post_adr.get("street", ""), "\n"))
                if "box" in post_adr and "extended" in post_adr:
                    strings.append("{} {}".format(get("box"), get("extended")))
                elif "box" in post_adr:
                    strings.append(get("box"))
                elif "extended" in post_adr:
                    strings.append(get("extended"))
                if "code" in post_adr and "city" in post_adr:
                    strings.append("{} {}".format(get("code"), get("city")))
                elif "code" in post_adr:
                    strings.append(get("code"))
                elif "city" in post_adr:
                    strings.append(get("city"))
                if "region" in post_adr and "country" in post_adr:
                    strings.append("{}, {}".format(get("region"),
                                                   get("country")))
                elif "region" in post_adr:
                    strings.append(get("region"))
                elif "country" in post_adr:
                    strings.append(get("country"))
                formatted_post_adr_dict[type].append('\n'.join(strings))
        return formatted_post_adr_dict

    def _add_post_address(self, type: str, box: StrList, extended: StrList,
                          street: StrList, code: StrList, city: StrList,
                          region: StrList, country: StrList) -> None:
        standard_types, custom_types, pref = self._parse_type_value(
            string_to_list(type, ","), self.address_types_v4
            if self.version == "4.0" else self.address_types_v3)
        if not standard_types and not custom_types and pref == 0:
            raise ValueError(f"Label for post address {street} is missing.")
        if len(custom_types) > 1:
            raise ValueError(f"Post address {street} got more than one custom "
                             "label: " + list_to_string(custom_types, ", "))
        adr_obj = self.vcard.add('adr')
        adr_obj.value = vobject.vcard.Address(
            box=convert_to_vcard("box address field", box, None),
            extended=convert_to_vcard("extended address field", extended, None),
            street=convert_to_vcard("street", street, None),
            code=convert_to_vcard("post code", code, None),
            city=convert_to_vcard("city", city, None),
            region=convert_to_vcard("region", region, None),
            country=convert_to_vcard("country", country, None))
        if self.version == "4.0":
            if pref > 0:
                adr_obj.params['PREF'] = str(pref)
        else:
            if pref > 0:
                standard_types.append("pref")
        if standard_types:
            adr_obj.params['TYPE'] = standard_types
        if custom_types:
            custom_label_count = 0
            for label in self.vcard.getChildren():
                if label.name == "X-ABLABEL" and label.group.startswith(
                        "itemadr"):
                    custom_label_count += 1
            group_name = "itemadr{}".format(custom_label_count + 1)
            adr_obj.group = group_name
            label_obj = self.vcard.add('x-ablabel')
            label_obj.group = group_name
            label_obj.value = custom_types[0]


class YAMLEditable(VCardWrapper):
    """Conversion of vcards to YAML and updating the vcard from YAML"""

    def __init__(self, vcard: vobject.base.Component,
                 supported_private_objects: list[str] | None = None,
                 version: str | None = None, localize_dates: bool = False
                 ) -> None:
        """Initialize attributes needed for yaml conversions

        :param supported_private_objects: the list of private property names
            that will be loaded from the actual vcard and represented in this
            pobject
        :param version: the version of the RFC to use in this card
        :param localize_dates: should the formatted output of anniversary
            and birthday be localized or should the iso format be used instead
        """
        self.supported_private_objects = supported_private_objects or []
        self.localize_dates = localize_dates
        super().__init__(vcard, version)

    #####################
    # getters and setters
    #####################

    def _get_private_objects(self) -> dict[str, LabeledStrs]:
        supported = [x.lower() for x in self.supported_private_objects]
        private_objects: dict[str, LabeledStrs] = {}
        for child in self.vcard.getChildren():
            lower = child.name.lower()
            if lower.startswith("x-") and lower[2:] in supported:
                key_index = supported.index(lower[2:])
                key = self.supported_private_objects[key_index]
                if key not in private_objects:
                    private_objects[key] = []
                ablabel = self._get_ablabel(child)
                private_objects[key].append(
                    {ablabel: child.value} if ablabel else child.value)
        # sort private object lists
        for value in private_objects.values():
            value.sort(key=multi_property_key)
        return private_objects

    def _add_private_object(self, key: str, value: str) -> None:
        self._add_labelled_property('X-' + key.upper(), value)

    def get_formatted_anniversary(self) -> str:
        return self._format_date_object(self.anniversary, self.localize_dates)

    def get_formatted_birthday(self) -> str:
        return self._format_date_object(self.birthday, self.localize_dates)

    #######################
    # object helper methods
    #######################

    @staticmethod
    def _format_date_object(date: Date | None, localize: bool) -> str:
        if not date:
            return ""
        if isinstance(date, str):
            return date
        if date.year == DEFAULT_YEAR and date.month != 0 and date.day != 0 \
                and date.hour == 0 and date.minute == 0 and date.second == 0:
            return date.strftime("--%m-%d")
        tz = date.tzname()
        if (tz and tz[3:]) or (date.hour != 0 or date.minute != 0
                               or date.second != 0):
            if localize:
                return date.strftime(locale.nl_langinfo(locale.D_T_FMT))
            utc_offset = -time.timezone / 60 / 60
            return date.strftime("%FT%T+{:02}:00".format(int(utc_offset)))
        if localize:
            return date.strftime(locale.nl_langinfo(locale.D_FMT))
        return date.strftime("%F")

    @staticmethod
    def _filter_invalid_tags(contents: str) -> str:
        for pat, repl in [('aim', 'AIM'), ('gadu', 'GADUGADU'),
                          ('groupwise', 'GROUPWISE'), ('icq', 'ICQ'),
                          ('xmpp', 'JABBER'), ('msn', 'MSN'),
                          ('yahoo', 'YAHOO'), ('skype', 'SKYPE'),
                          ('irc', 'IRC'), ('sip', 'SIP')]:
            contents = re.sub('X-messaging/'+pat+'-All', 'X-'+repl, contents,
                              flags=re.IGNORECASE)
        return contents

    @staticmethod
    def _parse_yaml(input: str) -> dict:
        """Parse a YAML document into a dictionary and validate the data to
        some degree.

        :param input: the YAML document to parse
        :returns: the parsed data structure
        """
        yaml_parser = YAML(typ='base')
        # parse user input string
        try:
            contact_data = yaml_parser.load(input)
        except (yaml.parser.ParserError, yaml.scanner.ScannerError,
                yaml.constructor.DuplicateKeyError) as err:
            raise ValueError(err)
        else:
            if not contact_data:
                raise ValueError("Found no contact information")

        # check for available data
        # at least enter name or organisation
        if not (contact_data.get("First name") or contact_data.get("Last name")
                or contact_data.get("Organisation")):
            raise ValueError("You must either enter a name or an organisation")
        return contact_data

    @staticmethod
    def _set_string_list(setter: Callable[[str, str | None], None],
                         key: str, data: dict[str, str | list[str]]
                         ) -> None:
        """Pre-process a string or list and set each value with the given
        setter

        :param setter: the setter method to add a value to a card
        :param key:
        :param data:
        """
        value = data.get(key)
        if value:
            if isinstance(value, str):
                setter(value, None)
            elif isinstance(value, dict):
                label, val = list(value.items())[0]
                setter(val, label)
            elif isinstance(value, list):
                for val in value:
                    if val:
                        if isinstance(val, dict):
                            label, v = list(val.items())[0]
                            setter(v, label)
                        else:
                            setter(val, None)
            else:
                raise ValueError(
                    "{} must be a string or a list of strings".format(key))

    def _set_date(self, target: str, key: str, data: dict) -> None:
        new = data.get(key)
        if not new:
            return
        if not isinstance(new, str):
            raise ValueError(f"{key} must be a string object.")
        if re.match(r"^text[\s]*=.*$", new):
            if self.version == "4.0":
                v1 = ', '.join(x.strip() for x in re.split(r"text[\s]*=", new)
                               if x.strip())
                if v1:
                    setattr(self, target, v1)
                return
            raise ValueError(f"Free text format for {key.lower()} only usable "
                             "with vcard version 4.0.")
        if re.match(r"^--\d\d-?\d\d$", new) and self.version != "4.0":
            raise ValueError(
                f"{key} format --mm-dd and --mmdd only usable with vcard "
                f"version 4.0. You may use {DEFAULT_YEAR} as placeholder, if "
                "the year is unknown.")
        try:
            v2 = string_to_date(new)
            if v2:
                setattr(self, target, v2)
            return
        except ValueError:
            pass
        raise ValueError(f"Wrong {key.lower()} format or invalid date\n"
                         "Use format yyyy-mm-dd or "
                         "yyyy-mm-ddTHH:MM:SS")

    def update(self, input: str) -> None:
        """Update this vcard with some yaml input

        :param input: a yaml string to parse and then use to update self
        """
        contact_data = self._parse_yaml(input)
        # update rev
        self._update_revision()

        # name
        self._delete_vcard_object("N")
        # although the "n" attribute is not explicitly required by the vcard
        # specification,
        # the vobject library throws an exception, if it doesn't exist
        # so add the name regardless if it's empty or not
        self._add_name(
            contact_data.get("Prefix", ""), contact_data.get("First name", ""),
            contact_data.get("Additional", ""),
            contact_data.get("Last name", ""), contact_data.get("Suffix", ""))
        if "Formatted name" in contact_data:
            self.formatted_name = contact_data.get("Formatted name", "")
        if not self.formatted_name:
            # Trigger the auto filling code in the setter.
            self.formatted_name = ""

        # nickname
        self._delete_vcard_object("NICKNAME")
        self._set_string_list(self._add_nickname, "Nickname", contact_data)

        # organisation
        self._delete_vcard_object("ORG")
        self._delete_vcard_object("X-ABSHOWAS")
        self._set_string_list(self._add_organisation, "Organisation",
                              contact_data)

        # kind
        self._delete_vcard_object(self._kind_attribute_name())
        try:
            self.kind = contact_data["Kind"]
        except KeyError:
            pass

        # role
        self._delete_vcard_object("ROLE")
        self._set_string_list(self._add_role, "Role", contact_data)

        # title
        self._delete_vcard_object("TITLE")
        self._set_string_list(self._add_title, "Title", contact_data)

        # phone
        self._delete_vcard_object("TEL")
        phone_data = contact_data.get("Phone")
        if phone_data:
            if isinstance(phone_data, dict):
                for type, number_list in phone_data.items():
                    if isinstance(number_list, str):
                        number_list = [number_list]
                    if isinstance(number_list, list):
                        for number in number_list:
                            if number:
                                self._add_phone_number(type, number)
                    else:
                        raise ValueError(
                            "Got no number or list of numbers for the "
                            f"phone number type {type}")
            else:
                raise ValueError("Missing type value for phone number field")

        # email
        self._delete_vcard_object("EMAIL")
        email_data = contact_data.get("Email")
        if email_data:
            if isinstance(email_data, dict):
                for type, email_list in email_data.items():
                    if isinstance(email_list, str):
                        email_list = [email_list]
                    if isinstance(email_list, list):
                        for email in email_list:
                            if email:
                                self.add_email(type, email)
                    else:
                        raise ValueError(
                            "Got no email or list of emails for the "
                            f"email address type {type}")
            else:
                raise ValueError("Missing type value for email address field")

        # impp
        self._delete_vcard_object("IMPP")
        impp_data = contact_data.get("Impp")
        if impp_data:
            if isinstance(impp_data, dict):
                for type, impp_list in impp_data.items():
                    if isinstance(impp_list, str):
                        impp_list = [impp_list]
                    if isinstance(impp_list, list):
                        for impp in impp_list:
                            if impp:
                                self._add_impp(type, impp)
                    else:
                        raise ValueError(
                            "Got no impp or list of impps for the "
                            f"impp address type {type}")
            else:
                raise ValueError("Missing type value for impp handle field")

        # post addresses
        self._delete_vcard_object("ADR")
        address_data = contact_data.get("Address")
        if address_data:
            if isinstance(address_data, dict):
                for type, post_adr_list in address_data.items():
                    if isinstance(post_adr_list, dict):
                        post_adr_list = [post_adr_list]
                    if isinstance(post_adr_list, list):
                        for post_adr in post_adr_list:
                            if isinstance(post_adr, dict):
                                address_not_empty = False
                                for key, value in post_adr.items():
                                    if key in ["Box", "Extended", "Street",
                                               "Code", "City", "Region",
                                               "Country"] and value:
                                        address_not_empty = True
                                        break
                                if address_not_empty:
                                    self._add_post_address(
                                        type, post_adr.get("Box", ""),
                                        post_adr.get("Extended", ""),
                                        post_adr.get("Street", ""),
                                        post_adr.get("Code", ""),
                                        post_adr.get("City", ""),
                                        post_adr.get("Region", ""),
                                        post_adr.get("Country", ""))
                            else:
                                raise ValueError(
                                    f"One of the {type} type address "
                                    "list items does not contain an address")
                    else:
                        raise ValueError("Got no address or list of addresses "
                                         f"for the post address type {type}")
            else:
                raise ValueError("Missing type value for post address field")

        # categories
        self._delete_vcard_object("CATEGORIES")
        cat_data = contact_data.get("Categories")
        if cat_data:
            if isinstance(cat_data, str):
                self._add_category([cat_data])
            elif isinstance(cat_data, list):
                only_contains_strings = True
                for sub_category in cat_data:
                    if not isinstance(sub_category, str):
                        only_contains_strings = False
                        break
                # if the category list only contains strings, pack all of them
                # in a single CATEGORIES vcard tag
                if only_contains_strings:
                    self._add_category(cat_data)
                else:
                    for sub_category in cat_data:
                        if sub_category:
                            if isinstance(sub_category, str):
                                self._add_category([sub_category])
                            else:
                                self._add_category(sub_category)
            else:
                raise ValueError(
                    "Category must be a string or a list of strings")

        # urls
        self._delete_vcard_object("URL")
        self._set_string_list(self._add_webpage, "Webpage", contact_data)

        # anniversary
        self._delete_vcard_object("ANNIVERSARY")
        self._delete_vcard_object("X-ANNIVERSARY")
        self._set_date('anniversary', 'Anniversary', contact_data)

        # birthday
        self._delete_vcard_object("BDAY")
        self._set_date('birthday', 'Birthday', contact_data)

        # private objects
        for supported in self.supported_private_objects:
            self._delete_vcard_object("X-{}".format(supported.upper()))
        private_data = contact_data.get("Private")
        if private_data:
            if isinstance(private_data, dict):
                for key, value_list in private_data.items():
                    if key in self.supported_private_objects:
                        if isinstance(value_list, str):
                            value_list = [value_list]
                        if isinstance(value_list, list):
                            for value in value_list:
                                if value:
                                    self._add_private_object(key, value)
                        else:
                            raise ValueError("Got no value or list of values "
                                             f"for the private object {key}")
                    else:
                        raise ValueError(
                            f"Private object key {key} was changed.\n"
                            "Supported private keys: " + ', '.join(
                                self.supported_private_objects))
            else:
                raise ValueError("Private objects must consist of a "
                                 "key : value pair.")

        # notes
        self._delete_vcard_object("NOTE")
        self._set_string_list(self._add_note, "Note", contact_data)

    def to_yaml(self) -> str:
        """Convert this contact to a YAML string

        The conversion follows the implicit schema that is given by the
        internal YAML template of khard.

        :returns: a YAML representation of this contact
        """

        translation_table = {
            "Formatted name": self.formatted_name,
            "Kind": self.kind,
            "Prefix": self._get_name_prefixes(),
            "First name": self._get_first_names(),
            "Additional": self._get_additional_names(),
            "Last name": self._get_last_names(),
            "Suffix": self._get_name_suffixes(),
            "Nickname": self.nicknames,
            "Organisation": self.organisations,
            "Title": self.titles,
            "Role": self.roles,
            "Phone": helpers.yaml_dicts(
                self.phone_numbers, defaults=["cell", "home"]),
            "Email": helpers.yaml_dicts(
                self.emails, defaults=["home", "work"]),
            "Impp": helpers.yaml_dicts(
                self.impps, defaults=["xmpp", "irc"]),
            "Categories": self.categories,
            "Note": self.notes,
            "Webpage": self.webpages,
            "Anniversary":
                helpers.yaml_anniversary(self.anniversary, self.version or
                                         self._default_version),
            "Birthday":
                helpers.yaml_anniversary(self.birthday, self.version or
                                         self._default_version),
            "Address": helpers.yaml_addresses(
                self.post_addresses, ["Box", "Extended", "Street", "Code",
                    "City", "Region", "Country"], defaults=["home"])
        }
        template = helpers.get_new_contact_template()
        yaml = YAML()
        yaml.indent(mapping=4, sequence=4, offset=2)
        template_obj = yaml.load(template)
        for key in template_obj:
            value = translation_table.get(key, None)
            template_obj[key] = helpers.yaml_clean(value)

        if self.supported_private_objects:
            template_obj["Private"] = helpers.yaml_clean(
                helpers.yaml_dicts(
                    self._get_private_objects(),
                    self.supported_private_objects
                ))

        # Also format multiline strings nested in lists or labelled properties.
        # Keep carriage returns quoted so YAML does not normalize them away.
        walk_tree(template_obj, map={
            "\n": lambda v: v if "\r" in v else LiteralScalarString(v),
        })
        stream = io.StringIO()
        yaml.dump(template_obj, stream)
        # posix standard: eof char must be \n
        return stream.getvalue() + "\n"


@contextlib.contextmanager
def atomic_write(dest: str, overwrite: bool = False) -> Iterator[IO[str]]:
    """Atomically write to the destination file.

    Optionally overwrite the path (using rename) rather than using `os.link`.
    """
    fd, src = tempfile.mkstemp(prefix=os.path.basename(dest), dir=os.path.dirname(dest))
    file = os.fdopen(fd, mode='w')
    try:
        yield file
    except Exception:
        try:
            file.close()
            os.unlink(src)
        except Exception:
            pass
        raise
    else:
        file.flush()
        file.close()
        if overwrite:
            os.rename(src, dest)
        else:
            try:
                os.link(src, dest)
            finally:
                os.unlink(src)


class Contact(YAMLEditable):

    def __init__(self, vcard: vobject.base.Component,
                 address_book: "address_book.VdirAddressBook", filename: str,
                 supported_private_objects: list[str] | None = None,
                 vcard_version: str | None = None,
                 localize_dates: bool = False) -> None:
        """Initialize the vcard object.

        :param vcard: the vCard to wrap
        :param address_book: a reference to the address book where this vcard
            is stored
        :param filename: the path to the file where this vcard is stored
        :param supported_private_objects: the list of private property names
            that will be loaded from the actual vcard and represented in this
            object
        :param vcard_version: the version of the RFC to use
        :param localize_dates: should the formatted output of anniversary and
            birthday be localized or should the iso format be used instead
        """
        self.address_book = address_book
        self.filename = filename
        super().__init__(vcard, supported_private_objects, vcard_version,
                         localize_dates)

    #######################################
    # factory methods to create new contact
    #######################################

    @classmethod
    def new(cls, address_book: "address_book.VdirAddressBook",
            supported_private_objects: list[str] | None = None,
            version: str | None = None, localize_dates: bool = False
            ) -> "Contact":
        """Create a new Contact from scratch"""
        vcard = vobject.vCard()
        uid = helpers.get_random_uid()
        filename = os.path.join(address_book.path, uid + ".vcf")
        card = cls(vcard, address_book, filename, supported_private_objects,
                   version, localize_dates)
        card.uid = uid
        return card

    @classmethod
    def from_file(cls, address_book: "address_book.VdirAddressBook",
                  filename: str, query: Query = AnyQuery(),
                  supported_private_objects: list[str] | None = None,
                  localize_dates: bool = False) -> "Contact | None":
        """Load a Contact object from a .vcf file if the plain file
        matches the query.

        :param address_book: the address book where this contact is stored
        :param filename: the file name of the .vcf file
        :param query: the query to search in the source file or None to load
            the file unconditionally
        :param supported_private_objects: the list of private property names
            that will be loaded from the actual vcard and represented in this
            object
        :param localize_dates: should the formatted output of anniversary
            and birthday be localized or should the iso format be used instead
        :returns: the loaded Contact or None if the file didn't match
        """
        with open(filename, "r") as file:
            contents = file.read()
        if query.match(contents):
            try:
                vcard = vobject.readOne(contents)
            except Exception:
                logger.warning("Filtering some problematic tags from %s",
                               filename)
                # if creation fails, try to repair some vcard attributes
                vcard = vobject.readOne(cls._filter_invalid_tags(contents))
            return cls(vcard, address_book, filename,
                       supported_private_objects, None, localize_dates)
        return None

    @classmethod
    def from_yaml(cls, address_book: "address_book.VdirAddressBook", yaml: str,
                  supported_private_objects: list[str] | None = None,
                  version: str | None = None, localize_dates: bool = False
                  ) -> "Contact":
        """Use this if you want to create a new contact from user input."""
        contact = cls.new(address_book, supported_private_objects, version,
                          localize_dates=localize_dates)
        contact.update(yaml)
        return contact

    @classmethod
    def from_vcards(cls, address_book: "address_book.VdirAddressBook",
                    data: str,
                    supported_private_objects: list[str] | None = None,
                    version: str | None = None, localize_dates: bool = False
                    ) -> list["Contact"]:
        """Create new contacts from vCard formatted user input.

        This is used to import a .vcf file, which may contain one or
        several vCards.  An existing UID is kept and also used as the file
        name, a missing UID is generated.  The version is only used for
        vCards that do not carry a version of their own, an imported vCard
        is never converted to another version.

        :param address_book: the address book the contacts will belong to
        :param data: one or several vCards as a single string
        :param supported_private_objects: the list of private property
            names that will be represented in the contacts
        :param version: the vCard version to use for unversioned vCards
        :param localize_dates: should the formatted output of anniversary
            and birthday be localized
        :returns: the imported contacts, in the order of the input
        :raises ValueError: if the input does not contain valid vCards
        """
        if not data.strip():
            raise ValueError("Found no contact information")
        try:
            components = list(vobject.readComponents(data))
        except (ValueError, vobject.base.ParseError):
            # if creation fails, try to repair some vcard attributes,
            # mirroring the behaviour of from_file()
            try:
                components = list(vobject.readComponents(
                    cls._filter_invalid_tags(data)))
            except (ValueError, vobject.base.ParseError) as err:
                raise ValueError(
                    f"Could not parse vcard input: {err}") from err
        if not components:
            raise ValueError("Found no contact information")

        contacts = []
        filenames = set()
        for component in components:
            if component.name != "VCARD":
                raise ValueError(
                    "Input is not a vcard but a {} component".format(
                        component.name.lower()))
            contact = cls(component, address_book, "",
                          supported_private_objects, version, localize_dates)
            if not (contact.get_first("fn") or contact._get_first_names()
                    or contact._get_last_names()
                    or contact.organisations):
                raise ValueError(
                    "You must either enter a name or an organisation")
            # Make sure the FN field exists, it is filled in from the N
            # field or stays empty for organisation only contacts.
            if not contact.formatted_name and contact.organisations:
                first_org = contact.organisations[0]
                if isinstance(first_org, dict):
                    first_org = list(first_org.values())[0]
                contact.formatted_name = list_to_string(first_org, ", ")
            uid = contact.uid or helpers.get_random_uid()
            if uid != contact.uid:
                contact.uid = uid
            # The UID becomes the file name, so it must not be able to
            # escape the address book directory.
            if uid in (".", "..") or "/" in uid or "\\" in uid \
                    or "\0" in uid:
                raise ValueError(
                    f"UID {uid!r} cannot be used as a file name")
            contact.filename = os.path.join(address_book.path,
                                            uid + ".vcf")
            if contact.filename in filenames:
                raise ValueError(f"Duplicate UID {uid} in vcard input")
            filenames.add(contact.filename)
            try:
                # Validate now so that a broken card later in the input
                # does not leave a half imported file behind.
                contact.vcard.serialize()
            except (ValueError, vobject.base.ValidateError) as err:
                raise ValueError(f"Vcard is not valid: {err}") from err
            contacts.append(contact)
        return contacts

    @classmethod
    def clone_with_yaml_update(cls, contact: "Contact", yaml: str,
                               localize_dates: bool = False
                               ) -> "Contact":
        """
        Use this if you want to clone an existing contact and replace its data
        with new user input in one step.
        """
        contact = cls(
            copy.deepcopy(contact.vcard), address_book=contact.address_book,
            filename=contact.filename,
            supported_private_objects=contact.supported_private_objects,
            localize_dates=localize_dates)
        contact.update(yaml)
        return contact

    ######################################
    # overwrite some default class methods
    ######################################

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Contact) and \
            self.pretty(False) == other.pretty(False)

    def __ne__(self, other: object) -> bool:
        return not self == other

    def pretty(self, verbose: bool = True) -> str:
        strings = []

        # Every vcard must have an FN field per the RFC.
        strings.append("Name: {}".format(self.formatted_name))
        # name
        if self._get_first_names() or self._get_last_names():
            names = self._get_name_prefixes() + self._get_first_names() + \
                self._get_additional_names() + self._get_last_names() + \
                self._get_name_suffixes()
            strings.append("Full name: {}".format(list_to_string(names, " ")))

        # kind
        if self.kind:
            strings.append("Kind: {}".format(self.kind))

        # organisation
        if self.organisations:
            strings += helpers.convert_to_yaml(
                "Organisation", self.organisations, 0, -1, False)

        # address book name
        if verbose:
            strings.append("Address book: {}".format(self.address_book))

        # kind
        if self.kind is not None:
            strings.append("Kind: {}".format(self.kind))

        # person related information
        if (self.birthday is not None or self.anniversary is not None
                or self.nicknames or self.roles or self.titles):
            strings.append("General:")
            if self.anniversary:
                strings.append("    Anniversary: {}".format(
                    self.get_formatted_anniversary()))
            if self.birthday:
                strings.append(
                    "    Birthday: {}".format(self.get_formatted_birthday()))
            if self.nicknames:
                strings += helpers.convert_to_yaml(
                    "Nickname", self.nicknames, 4, -1, False)
            if self.roles:
                strings += helpers.convert_to_yaml(
                    "Role", self.roles, 4, -1, False)
            if self.titles:
                strings += helpers.convert_to_yaml(
                    "Title", self.titles, 4, -1, False)

        # phone numbers
        if self.phone_numbers:
            strings.append("Phone")
            for type, number_list in sorted(self.phone_numbers.items(),
                                            key=lambda k: k[0].lower()):
                strings += helpers.convert_to_yaml(
                    type, number_list, 4, -1, False)

        # email addresses
        if self.emails:
            strings.append("E-Mail")
            for type, email_list in sorted(self.emails.items(),
                                           key=lambda k: k[0].lower()):
                strings += helpers.convert_to_yaml(
                    type, email_list, 4, -1, False)

        # impp addresses
        if self.impps:
            strings.append("IMPP")
            for type, impp_list in sorted(self.impps.items(),
                                           key=lambda k: k[0].lower()):
                strings += helpers.convert_to_yaml(
                    type, impp_list, 4, -1, False)

        # post addresses
        if self.post_addresses:
            strings.append("Address")
            for type, post_adr_list in sorted(
                    self.get_formatted_post_addresses().items(),
                    key=lambda k: k[0].lower()):
                strings += helpers.convert_to_yaml(
                    type, post_adr_list, 4, -1, False)

        # private objects
        if self._get_private_objects().keys():
            strings.append("Private:")
            for object in self.supported_private_objects:
                if object in self._get_private_objects():
                    strings += helpers.convert_to_yaml(
                        object, self._get_private_objects().get(object), 4, -1,
                        False)

        # misc stuff
        if self.categories or self.webpages or self.notes or (verbose
                                                              and self.uid):
            strings.append("Miscellaneous")
            if verbose and self.uid:
                strings.append("    UID: {}".format(self.uid))
            if self.categories:
                strings += helpers.convert_to_yaml(
                    "Categories", self.categories, 4, -1, False)
            if self.webpages:
                strings += helpers.convert_to_yaml(
                    "Webpage", self.webpages, 4, -1, False)
            if self.notes:
                strings += helpers.convert_to_yaml(
                    "Note", self.notes, 4, -1, False)
        return '\n'.join(strings) + '\n'

    def write_to_file(self, overwrite: bool = False) -> None:
        # make sure, that every contact contains a uid
        if not self.uid:
            self.uid = helpers.get_random_uid()
        try:
            with atomic_write(self.filename, overwrite=overwrite) as f:
                f.write(self.vcard.serialize())
        except vobject.base.ValidateError as err:
            raise Cancelled(f"Vcard is not valid.\n{err}", 4)
        except OSError as err:
            raise Cancelled(f"Can't write\n{err}", 4)

    def delete_vcard_file(self) -> None:
        try:
            os.remove(self.filename)
        except OSError as err:
            logger.error("Can not remove vCard file: %s", err)

    @classmethod
    def get_properties(cls) -> list[str]:
        """Return the property names that are defined on this class."""
        return [name for name in dir(Contact)
                if isinstance(getattr(Contact, name), property)]
