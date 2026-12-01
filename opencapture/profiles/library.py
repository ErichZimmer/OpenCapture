import re

from ..adapters.registry import AdapterRegistry
from ..projects.folders import app_data_root
from ..projects.store import decode_record
from ..user_state import UserState
from ..validation import ProjectError, object_fields
from .definitions import PROFILE_CATEGORIES, check_profile_record, validate_profile


class ProfileLibrary:
    def __init__(self, folder=None, *, state=None, adapters=None):
        self.state = state if state is not None else UserState(folder, profiles_only=True)
        self.lock = self.state.lock
        self.adapters = adapters

    def _records(self, manifest):
        library = {'revision': manifest['profileRevision']}

        for kind, category in PROFILE_CATEGORIES.items():
            records = []
            entries = manifest['profiles'][kind]

            for identifier, file in entries.items():
                path, contents = self.state.read(manifest, file)
                record = decode_record(contents, path.name)

                if (
                    not isinstance(record, dict)
                    or record.get('type') != kind
                    or record.get('id') != identifier
                ):
                    message = f'Profile {path.name} does not match its manifest entry.'
                    raise ProjectError(message, 409)

                record.pop('type')
                records.append(check_profile_record(category, record))

            library[category] = records

        return library

    def read(self):
        with self.lock:
            manifest = self.state.manifest()
            return self._records(manifest)

    def _adapter_ids(self, manifest):
        if self.state.profile_prefix and (
            self.adapters is None or self.adapters.state.root == self.state.root
        ):
            return manifest['adapters']

        registry = self.adapters or AdapterRegistry(UserState(app_data_root()))
        return {row['id'] for row in registry.catalog()['adapters']}

    def change(self, category, identifier, body, delete=False):
        kind = next((kind for kind, name in PROFILE_CATEGORIES.items() if name == category), None)
        if kind is None or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,119}', identifier):
            raise ProjectError('Unknown profile.', 404)

        keys = ('revision',) if delete else ('revision', 'profile')
        object_fields(body, keys, keys)

        revision = body['revision']
        if type(revision) is not int or revision < 1:
            raise ProjectError('A valid profile library revision is required.')

        with self.lock:
            manifest = self.state.manifest_for_update()
            library = self._records(manifest)
            records = library[category]
            previous = next((item for item in records if item['id'] == identifier), None)
            updated = None if delete else validate_profile(category, body['profile'], identifier)

            adapter = updated.get('adapter') if updated else None
            if adapter and adapter not in self._adapter_ids(manifest):
                raise ProjectError('Choose an installed adapter.')

            if updated == previous:
                return library
            if revision != library['revision']:
                message = (
                    'Another save changed the profile library. '
                    'Reopen Profiles to load the latest version.'
                )
                raise ProjectError(message, 409)

            if updated:
                name = updated['name'].casefold()
                duplicate_name = any(
                    item['id'] != identifier and item['name'].casefold() == name for item in records
                )
                if duplicate_name:
                    raise ProjectError('A profile with this name already exists.')

            if previous is None:
                records.append(updated)
            elif delete:
                records.remove(previous)
            else:
                records[records.index(previous)] = updated

            library['revision'] += 1
            manifest['profileRevision'] = library['revision']
            file, contents = (
                self.state.profile_file(kind, updated) if updated is not None else (None, None)
            )
            entries = manifest['profiles'][kind]
            self.state.replace(manifest, entries, identifier, file, contents)

            return library
