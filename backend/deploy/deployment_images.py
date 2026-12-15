"""Validate application image references and optional existing registry Secret names."""
import re


DNS_LABEL = r'[a-z0-9](?:[a-z0-9-]*[a-z0-9])?'
DNS_NAME = DNS_LABEL + r'(?:\.' + DNS_LABEL + r')*'
REPOSITORY_COMPONENT = r'[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*'
REMOTE_IMAGE = (r'(?P<host>' + DNS_NAME + r')(?::(?P<port>[0-9]+))?/' +
                REPOSITORY_COMPONENT + r'(?:/' + REPOSITORY_COMPONENT +
                r')*@sha256:[a-f0-9]{64}')


def image_settings(image, image_pull_secret=None):
    if not isinstance(image, str):
        raise ValueError('Invalid application image')
    local = re.fullmatch(r'localhost/file-platform-api:auth-[a-f0-9]{12}', image)
    remote = re.fullmatch(REMOTE_IMAGE, image)
    if not local and (not remote or remote['host'] == 'localhost' or
                      ('.' not in remote['host'] and not remote['port']) or
                      len(remote['host']) > 253 or
                      (remote['port'] and not 1 <= int(remote['port']) <= 65535)):
        raise ValueError('Expected a content-derived localhost image or remote repository@sha256 digest image')
    if image_pull_secret is not None and (
            not isinstance(image_pull_secret, str) or len(image_pull_secret) > 253 or
            not re.fullmatch(DNS_NAME, image_pull_secret)):
        raise ValueError('image pull secret must be one Kubernetes DNS subdomain name')
    return ('Never' if local else 'IfNotPresent',
            {} if image_pull_secret is None else {'imagePullSecrets': [{'name': image_pull_secret}]})
