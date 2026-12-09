def assignment_request(workspace, section, value):
    project = workspace['project']
    body = {'revision': project['revision'], section: value}
    if section == 'cameras':
        category = 'cameraDevices'
        previous = project['cameras']
        requested = value
    elif section == 'synchronizer':
        category = 'devices'
        previous = project['synchronizer']['registrations']
        requested = value['registrations']
    else:
        return body

    added = {row['deviceId'] for row in requested} - {
        row['deviceId'] for row in previous
    }
    body['selectedIdentities'] = {
        device['id']: device['selectionIdentity']
        for device in workspace['opensync'][category]
        if device['id'] in added
    }
    return body
