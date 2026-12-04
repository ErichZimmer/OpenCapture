from io import BytesIO

from flask import Blueprint, jsonify, request, send_file

from ..validation import ProjectError, object_fields


def calibration_routes(service, payload):
    api = Blueprint(
        'calibration',
        __name__,
        url_prefix='/api/projects/<project>/calibration',
    )

    @api.get('/saved')
    def saved(project):
        return jsonify(groups=service.dataset_for(project).groups())

    @api.post('/<token>')
    def open_utility(project, token):
        data = payload()
        object_fields(data, ('retain',))
        retain = data.get('retain', True)
        return jsonify(service.open(project, token, retain=retain))

    @api.get('/<token>')
    def status(project, token):
        return jsonify(service.status(project, token))

    @api.post('/<token>/<action>')
    def apply(project, token, action):
        return jsonify(service.action(project, token, action, payload()))

    @api.get('/<token>/frame/<slot>')
    def frame(project, token, slot):
        group = request.args.get('group')
        if group is not None:
            if not group.isascii() or not group.isdecimal() or len(group) > 18:
                raise ProjectError('Invalid capture number.')
            group = int(group)

        if token == 'saved':
            image = service.dataset_for(project).frame(group, slot)
        else:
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
