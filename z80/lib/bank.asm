;; provides: bly_bank_at bly_bank_init bly_bank_home bly_bank_udg_home
;; needs: bly_fail
;; uses: bly_bank_count
;; targets: zx48
;; Banked arrays (DESIGN.md, "Banked arrays"): a 128's spare banks behind the window at C000h-FFFFh. A program
;; with banked arrays is laid out below C000h by the builder, so nothing of it is ever paged out, and its banked
;; arrays share one 64K space: banks 1, 3, 4 and 6, in that order, 16K each (the ones a 128's RAM disk uses; 0 is
;; BASIC's top bank and stays as it is, 7 is 128 BASIC's, 2 and 5 are always in view). bly_bank_count is how many of
;; the four the arrays use. bly_exit (plat_zx.asm) puts back BANKM and the UDGs as they were.
;; bly_bank_init  the program's first act: a 128, or a failure; the UDGs copied below the window and UDG pointed
;;                at the copy (the ROM finds them whatever bank is in the window); the banks used zeroed, as slots
;;                start; the bank that was in the window put back.   fails: banked arrays need a 128
;;                clobbers: AF BC DE HL
;; bly_bank_at    in: DE=index HL=the array's offset in the banked space B=1 for 2-byte elements, 0 for bytes
;;                out: HL=the element's address in the window, with its bank paged in (an OUT only when the bank
;;                changes; BANKM kept true, as the 128's ROM expects)   clobbers: AF BC DE

BANKM   equ 5B5Ch                   ; the 128's copy of what was last written to 7FFDh
UDG     equ 5C7Bh

;; routine bly_bank_at
bly_bank_at:
        dec b
        jr nz,.bytes
        ex de,hl
        add hl,hl                   ; a 2-byte element: twice the index
        ex de,hl
.bytes: add hl,de                   ; the offset in the banked space (under 64K)
        ld a,h
        rlca
        rlca
        and 3                       ; its top two bits: which of the four banks
        ld e,a
        ld d,0
        ld a,h
        or 0C0h
        ld h,a                      ; the rest: where in the window
        push hl
        ld hl,.map
        add hl,de
        ld e,(hl)                   ; the bank itself
        pop hl
        ld a,(.cur)
        cp e
        ret z                       ; already in the window
        ld a,e
        ld (.cur),a
        ld a,(BANKM)
        and 0F8h
        or e
        ld (BANKM),a
        ld bc,7FFDh
        out (c),a
        ret
.map:   db 1, 3, 4, 6
.cur:   db 0                        ; the bank in the window now
;; end bly_bank_at

;; routine bly_bank_init (brings bly_bank_at)
bly_bank_init:
        ld a,(BANKM)
        ld (bly_bank_home),a        ; for bly_exit to put back
        ld hl,(UDG)
        ld (bly_bank_udg_home),hl
        and 7
        ld (bly_bank_at.cur),a
        ld hl,0C000h                ; a 128? Banks 1 and 3 must be two places: 55h into 1, AAh into 3, read 1 again
        ld a,1
        call .page
        ld e,(hl)
        ld (hl),55h
        ld a,3
        call .page
        ld d,(hl)
        ld (hl),0AAh
        ld a,1
        call .page
        ld c,(hl)                   ; still 55h on a 128
        ld a,3
        call .page
        ld (hl),d                   ; each as it was: 3, then 1 (on a 48K they're one byte, and this leaves it so)
        ld a,1
        call .page
        ld (hl),e
        ld a,(bly_bank_home)
        and 7
        call .page
        ld a,c
        cp 55h
        jr z,.udgs
        ld hl,.no128
        jp bly_fail
.no128: db "banked arrays need a 128",0
.udgs:  ld hl,(UDG)                 ; (the window holds what it held at the start: BASIC's UDGs are there)
        ld de,.copy
        ld bc,168
        ldir
        ld hl,.copy
        ld (UDG),hl
        ld de,bly_bank_at.map
        ld a,bly_bank_count
.zero:  push af
        ld a,(de)
        push de
        call .page
        ld hl,0C000h
        ld de,0C001h
        ld bc,3FFFh
        ld (hl),0
        ldir
        pop de
        inc de
        pop af
        dec a
        jr nz,.zero
        ld a,(bly_bank_home)
        and 7
                                    ; (falls into .page: the window as it was)
.page:  push bc                     ; A = a bank: BANKM's ROM and screen bits kept
        ld b,a
        ld a,(BANKM)
        and 0F8h
        or b
        ld (BANKM),a
        ld bc,7FFDh
        out (c),a
        pop bc
        ret
.copy:  ds 168                      ; the UDGs, below the window
;; end bly_bank_init

bly_bank_home: db 0FFh              ; BANKM at the start (FFh: not started, and bly_exit leaves the banks alone)
bly_bank_udg_home: dw 0             ; UDG at the start
