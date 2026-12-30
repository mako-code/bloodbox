/* x86-64 System V. Keep the values in registers through the entire gate
 * interval. No calls, spills or reloads between "armed" and release.
 * This code runs as an ordinary unprivileged process inside the guest. */
.text
.macro hold name, load, type, upper=0
.globl \name
.type \name,@function
\name:
    fninit
    fldcw 284(%rdi)
    ldmxcsr 280(%rdi)
    fldl 272(%rdi)
    movq 256(%rdi), %r10
    movq 264(%rdi), %r11
    \load 0(%rdi), %\type\()0
    \load 64(%rdi), %\type\()7
    \load 128(%rdi), %\type\()14
    \load 192(%rdi), %\type\()15
    .if \upper
    vmovdqu64 288(%rdi), %zmm31
    kmovw 352(%rdi), %k4
    .endif
    movl %r8d,(%rdx)
1:
    pause
    cmpl %r8d,(%rcx)
    je 1b
    \load %\type\()0, 0(%rsi)
    \load %\type\()7, 64(%rsi)
    \load %\type\()14, 128(%rsi)
    \load %\type\()15, 192(%rsi)
    .if \upper
    vmovdqu64 %zmm31, 288(%rsi)
    kmovw %k4, 352(%rsi)
    .endif
    movq %r10, 256(%rsi)
    movq %r11, 264(%rsi)
    fstpl 272(%rsi)
    stmxcsr 280(%rsi)
    fnstcw 284(%rsi)
    fninit
    ldmxcsr default_mxcsr(%rip)
    .ifnc \type,xmm
    vzeroupper
    .endif
    ret
.size \name,.-\name
.endm
hold hold_sse2, movdqu, xmm
hold hold_avx, vmovdqu, ymm
hold hold_avx512, vmovdqu64, zmm, 1
.section .rodata
.balign 4
default_mxcsr: .long 0x1f80
.section .note.GNU-stack,"",@progbits
