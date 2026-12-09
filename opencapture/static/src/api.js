export async function request(path, method = 'GET', payload, signal) {
    const options = {
        method,
        signal,
        headers: {Accept: 'application/json'},
        cache: 'no-store'
    };
    if (payload !== undefined) {
        options.headers['Content-Type'] = 'application/json';
        options.body = JSON.stringify(payload);
    }

    let response;
    try {
        response = await fetch(path, options);
    } catch (error) {
        throw new Error('The capture host could not be reached. Check the connection and try again.', {cause: error});
    }

    if (response.status === 204) {
        return;
    }

    let result;
    try {
        result = await response.json();
    } catch (cause) {
        const message = `Incomplete response from the capture host (HTTP ${response.status}).`;
        const error = new Error(message, {cause});
        error.status = response.status;
        throw error;
    }

    if (!response.ok) {
        const error = new Error(result.error ?? `The capture host returned HTTP ${response.status}.`);
        error.status = response.status;
        throw error;
    }

    return result;
}

export function listProjects() {
    return request('/api/projects');
}

export function readProject(id) {
    return request(`/api/projects/${encodeURIComponent(id)}`);
}

export function createProject(properties) {
    return request('/api/projects', 'POST', properties);
}

export function saveProjectSection(project, section, value, profileRevision, selectedIdentities) {
    return request(
        `/api/projects/${encodeURIComponent(project.id)}/${section}`,
        'PUT',
        {
            revision: project.revision,
            profileRevision,
            selectedIdentities,
            [section]: value
        }
    );
}
