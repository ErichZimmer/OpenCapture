"""Same-origin calibration endpoints, scoped to a project and owner session."""

from io import BytesIO

from flask import Blueprint, jsonify, request, send_file

from .validation import ProjectError, object_fields


def calibration_routes(service, payload):
    api = Blueprint(
        'calibration',
        __name__,
        url_prefix='/api/projects/<project>/calibration/<token>',
    )

    @api.post('')
    def open_utility(project, token):
        data = payload()
        object_fields(data, ('saveTiffs',))

        # Clients from the original acquisition UI always saved on Start.
        save_tiffs = data.get('saveTiffs', True)
        session = service.open(project, token, save_tiffs=save_tiffs)

        return jsonify(session)

    @api.get('')
    def status(project, token):
        return jsonify(service.status(project, token))

    @api.post('/<action>')
    def apply(project, token, action):
        return jsonify(service.action(project, token, action, payload()))

    @api.get('/frame/<slot>')
    def frame(project, token, slot):
        group = request.args.get('group')
        if group is not None:
            if not group.isascii() or not group.isdecimal() or len(group) > 18:
                raise ProjectError('Invalid capture number.')
            group = int(group)

        image = service.image(project, token, slot, group)
        if image is None:
            return '', 204

        display = image
        if image.mode != 'L':
            # Scale only the browser rendition. Disk retains the complete sensor samples.
            high = 2 ** image.info.get('sensorBits', 16) - 1
            display = image.convert('I').point(lambda value: value * (255 / high)).convert('L')

        encoded = BytesIO()
        display.save(encoded, format='PNG')
        encoded.seek(0)

        return send_file(encoded, mimetype='image/png', max_age=0)

    @api.errorhandler(RuntimeError)
    def adapter_error(error):
        return jsonify(error=str(error)), 503

    return api
