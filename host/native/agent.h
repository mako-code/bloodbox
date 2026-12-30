#pragma once
// Guest and host agree on the native x86-64 wire.h records. Never send
// the padding between their variable-length fields over a service port.
#define BB_AGENT_NAME "org.bloodbox.agent"
#define BB_AGENT_HELLO "bloodbox/1\n"
#define BB_RAW_NAME "org.bloodbox.port"
