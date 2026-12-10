"""Run a Django ORM denial probe with an explicitly scoped disposable role."""

import os

from django.db import DatabaseError, connections

from .governance import RecordVersion
from .models import Stream


def probe():
    config = connections.databases["default"].copy()
    config["USER"] = os.environ["PATHUP_TEST_PROBE_USER"]
    config["PASSWORD"] = os.environ["PATHUP_TEST_PROBE_PASSWORD"]
    if config["NAME"] != "test_pathup_db_v2_phase2c_security" or not config["USER"].startswith("pathup_v2_sec_"):
        raise RuntimeError("The privilege probe requires isolated Phase 2C credentials")
    connections.databases["phase2c_probe"] = config
    operations = [RecordVersion.objects.using("phase2c_probe").filter(pk=-1)]
    if config["USER"] != "pathup_v2_sec_publisher":
        operations.append(Stream.objects.using("phase2c_probe").filter(pk=-1))
    for query in operations:
        field = "version_no" if query.model is RecordVersion else "title"
        try:
            query.update(**{field: 1 if field == "version_no" else "denied"})
        except DatabaseError as exc:
            if exc.args[0] in (1044, 1142, 1143):
                continue
            raise
        raise RuntimeError("An unauthorized ORM modification was accepted")
