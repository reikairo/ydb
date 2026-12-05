#pragma once

#include "portable-linux.h"

#if defined(_musl_)
#   include "portable-musl.h"
#endif

#if defined(__APPLE__)
/* no reentrant resolver on macOS: util-int.c takes its mutex path instead */
#   undef HAVE_GETHOSTBYNAME_R
#   undef HAVE_GETHOSTBYADDR_R
#endif
