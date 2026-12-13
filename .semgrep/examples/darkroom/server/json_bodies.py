import json


def parsed(request):
    # ruleid: darkroom-json-bodies-through-validate
    return json.loads(request.body.decode())


def parsed_raw(request):
    # ruleid: darkroom-json-bodies-through-validate
    return json.loads(request.body)


def parsed_validated(request, validate):
    # ok: darkroom-json-bodies-through-validate
    return validate.json_object(request.body, limit=1000)


def stored(row):
    # ok: darkroom-json-bodies-through-validate
    return json.loads(row.params)
