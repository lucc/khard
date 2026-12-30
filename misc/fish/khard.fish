# Fish completion definition for khard.
# Install by copying to a directory where fish searches for completions, for
# example ~/.config/fish/completions.

function __khard_subcommand --description 'Test if one of the given subcommands is used'
    __fish_seen_subcommand_from $argv
end

function __khard_no_subcommand --description 'Test if no subcommand is given yet'
    not __fish_seen_subcommand_from $__khard_subcommands
end

function __khard_fields --description 'Print the names of the output fields'
    # Khard lists them in the error message for an unknown field.
    khard list --fields help 2>&1 | string match -gr 'Accepted fields are (.*)\.$' \
        | string split ', ' | string trim -c '"'
end

function __khard_search_fields --description 'Print the field names that a search term can start with'
    # These are only names of output fields.
    __khard_fields | string match -vr '^(index|phone|email|impp|address_book)$' | string replace -r '$' :
end

# The subcommands and their aliases, grouped by the options that they have.
set -g __khard_list list ls
set -g __khard_show show details
set -g __khard_birthdays birthdays bdays
set -g __khard_postaddress postaddress post postaddr
set -g __khard_new new add
set -g __khard_edit edit modify ed
set -g __khard_copy_move copy cp move mv
set -g __khard_remove remove delete del rm
set -g __khard_filename filename file
set -g __khard_sort $__khard_list $__khard_show email phone $__khard_postaddress add-email merge \
    $__khard_edit $__khard_copy_move $__khard_remove $__khard_filename
set -g __khard_search $__khard_sort $__khard_birthdays
set -g __khard_subcommands $__khard_search $__khard_new addressbooks abooks template

complete -c khard -f

# Global options
complete -c khard -s h -l help -d 'Show a short help message'
complete -c khard -n __khard_no_subcommand -s v -l version -d 'Show version information'
complete -c khard -n __khard_no_subcommand -s c -l config -rF -d 'Config file to use'
complete -c khard -n __khard_no_subcommand -l debug -d 'Enable debug output'
complete -c khard -n __khard_no_subcommand -l skip-unparsable -d 'Skip unparsable vCard files'

# Subcommands
complete -c khard -n __khard_no_subcommand -a "$__khard_list" -d 'List all (selected) contacts'
complete -c khard -n __khard_no_subcommand -a "$__khard_show" -d 'Show details for a contact'
complete -c khard -n __khard_no_subcommand -a template -d 'Print an empty yaml template'
complete -c khard -n __khard_no_subcommand -a "$__khard_birthdays" -d 'List birthdays'
complete -c khard -n __khard_no_subcommand -a email -d 'List email addresses'
complete -c khard -n __khard_no_subcommand -a phone -d 'List phone numbers'
complete -c khard -n __khard_no_subcommand -a "$__khard_postaddress" -d 'List postal addresses'
complete -c khard -n __khard_no_subcommand -a "$__khard_new" -d 'Create a new contact'
complete -c khard -n __khard_no_subcommand -a add-email -d 'Add email address from email header to a contact'
complete -c khard -n __khard_no_subcommand -a merge -d 'Merge two contacts'
complete -c khard -n __khard_no_subcommand -a "$__khard_edit" -d 'Edit a contact'
complete -c khard -n __khard_no_subcommand -a 'copy cp' -d 'Copy a contact to another address book'
complete -c khard -n __khard_no_subcommand -a 'move mv' -d 'Move a contact to another address book'
complete -c khard -n __khard_no_subcommand -a "$__khard_remove" -d 'Delete a contact'
complete -c khard -n __khard_no_subcommand -a 'addressbooks abooks' -d 'List available address books'
complete -c khard -n __khard_no_subcommand -a "$__khard_filename" -d 'List internal file names'

# Address book options
complete -c khard -n "__khard_subcommand $__khard_search $__khard_new" -s a -l addressbook -x \
    -a '(__fish_append , (khard addressbooks))' -d 'Address books to use'
complete -c khard -n "__khard_subcommand $__khard_copy_move merge" -s A -l target-addressbook -x \
    -a '(__fish_append , (khard addressbooks))' -d 'Address book of the target'

# Search options
complete -c khard -n "__khard_subcommand $__khard_search" -a '(__khard_search_fields)' -d 'Field to search in'
complete -c khard -n "__khard_subcommand $__khard_search" -s f -l search-in-source-files \
    -d 'Look into source vcf files to speed up search queries'
complete -c khard -n '__khard_subcommand merge' -s t -l target-contact -l target -x \
    -a '(__khard_search_fields)' -d 'Search for a matching target contact'

# Sort options
set -l names 'first_name last_name formatted_name'
complete -c khard -n "__khard_subcommand $__khard_sort $__khard_birthdays" -s d -l display -x -a $names \
    -d 'Name to display in the table'
complete -c khard -n "__khard_subcommand $__khard_sort" -s g -l group-by-addressbook -d 'Group table by address book'
complete -c khard -n "__khard_subcommand $__khard_sort" -s r -l reverse -d 'Reverse order of table'
complete -c khard -n "__khard_subcommand $__khard_sort" -s s -l sort -x -a $names -d 'Name to sort the table by'

# Options of single subcommands
complete -c khard -n "__khard_subcommand $__khard_list $__khard_birthdays email phone $__khard_postaddress" \
    -s p -l parsable -d 'Machine readable format'
complete -c khard -n "__khard_subcommand $__khard_list" -s F -l fields -x \
    -a '(__fish_append , (__khard_fields))' -d 'Fields to show'
complete -c khard -n "__khard_subcommand $__khard_show" -l format -x -a 'pretty yaml vcard' -d 'Output format'
complete -c khard -n "__khard_subcommand $__khard_show" -s o -l output-file -rF -d 'Output file, default: stdout'
complete -c khard -n '__khard_subcommand email' -l remove-first-line -d 'Remove first line from parsable output'
complete -c khard -n "__khard_subcommand $__khard_new $__khard_edit add-email" -s i -l input-file -rF \
    -d 'Input file, default: stdin'
complete -c khard -n "__khard_subcommand $__khard_new $__khard_edit" -l open-editor -l edit \
    -d 'Open text editor after creation of new contact'
complete -c khard -n "__khard_subcommand $__khard_new add-email" -l vcard-version -x -a '3.0 4.0' \
    -d 'vCard version for new contact'
complete -c khard -n '__khard_subcommand add-email' -s H -l headers -x -d 'Header fields to extract contacts from'
complete -c khard -n '__khard_subcommand add-email' -l skip-already-added -d 'Skip already added email addresses'
complete -c khard -n "__khard_subcommand $__khard_edit" -l format -x -a 'yaml vcard' -d 'File format to use when editing'
complete -c khard -n "__khard_subcommand $__khard_remove" -l force -d 'Remove contact without confirmation'
