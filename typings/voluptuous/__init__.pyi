# Home Assistant replaces voluptuous with probatio when it starts, and types its
# schemas as probatio's. The integration still imports voluptuous, because the
# minimum Home Assistant version has no probatio. This tells mypy the same.
from probatio import *
