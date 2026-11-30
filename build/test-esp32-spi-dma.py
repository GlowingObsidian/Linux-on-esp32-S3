#!/usr/bin/env python3
"""Check actual SPI DMA callbacks with emulated SRAM/descriptors and faults.

Does not prove electrical transfers, hardware register timing, or cache behavior.
"""
from pathlib import Path
import importlib.util
import subprocess
import tempfile

spec = importlib.util.spec_from_file_location('spi_pio', Path(__file__).with_name('test-esp32-spi.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)  # also runs the unchanged PIO regression suite
constants = '\n'.join(line for line in m.s.splitlines() if line.startswith(('#define SPI_', '#define ESP32_SPI_FIFO_SIZE', '#define GDMA_')))
shim = m.shim
shim = shim[:shim.index('static int esp32_spi_dma_transfer(')]
shim = shim.replace('void *gdma; void *dev; bool dma_failed, psram_tx_only; };', '''
    u8 *gdma, *dma_sram; u32 dma_phys; int irq; unsigned done;
    void *dev; bool dma_failed, psram_tx_only; u32 dma_chunks, dma_bytes, dma_errors;
    u32 psram_chunks, psram_bytes, psram_errors, psram_fallbacks, psram_staged;
    u8 *psram_stage;
    u32 dma_sck_hz, dma_setup_us, dma_prefill_us, dma_wait_us, dma_finish_us; };''')
shim += r'''
#define dev_warn(d,...) do { (void)(d); fprintf(stderr,__VA_ARGS__); } while(0)
#define dev_err_ratelimited(d,...) do { (void)(d); fprintf(stderr,__VA_ARGS__); } while(0)
#define min_t(t,a,b) ((t)(a)<(t)(b)?(t)(a):(t)(b))
#define writel(v,p) (*(u32 *)(p)=(v))
#define readl(p) (*(u32 *)(p))
#define memset_io memset
#define WRITE_ONCE(p,v) ((p)=(v))
#define READ_ONCE(p) (p)
#define round_down(x,a) ((x)&~((a)-1))
#define ALIGN(x,a) round_down((x)+(a)-1,a)
#define IS_ALIGNED(x,a) (!((x)&((a)-1)))
#define wmb() ((void)0)
#define rmb() ((void)0)
#define reinit_completion(p) (*(p)=0)
#define wait_for_completion_timeout(p,t) (*(p))
static unsigned irq_syncs;
#define synchronize_irq(i) ((void)(i), (void)++irq_syncs)
#define readl_poll_timeout_atomic(p,v,c,d,t) ((v)=poll_register(p), (c)?0:-ETIMEDOUT)
typedef u32 ktime_t;
static ktime_t ticks;
#define ktime_get() (++ticks)
#define ktime_us_delta(end,start) ((end)-(start))
static unsigned dma_chunks;
static bool drop_irq, bad_rx_length, drop_eof, descriptor_error;
static bool held_tx_owner, held_tail_owner, bad_tx_length, drop_rx_eof;
static bool prefill_timeout, prefill_error, prefill_done, prefill_checked;
static u8 *gdma_regs;
static unsigned inject_fifo_error;
'''
if 'esp32_mspi_access_lock' in m.s:
    shim += r'''
#define TEST_MSPI_LOCK 1
static bool esp32_mspi_access_lock;
static bool *mock_lock(bool *lock) {
    assert(!*lock);
    *lock = true;
    return lock;
}
static void mock_unlock(bool **lock) {
    assert(**lock);
    **lock = false;
}
#define guard(kind) __attribute__((cleanup(mock_unlock))) bool *mspi_guard = mock_lock
'''
if 'static bool psram_tx;' in m.s:
    shim += r'''
#define CONFIG_XTENSA_SMP_ESP32 1
static bool psram_tx, reject_writeback;
static u32 psram_addr;
static unsigned writebacks;
static bool esp32_writeback_dma_buffer(const void *ptr, unsigned len) {
    assert(IS_ALIGNED((uintptr_t)ptr | len, 64));
#ifdef TEST_MSPI_LOCK
    assert(esp32_mspi_access_lock);
#endif
    writebacks++;
    psram_addr = reject_writeback ? 0 : (u32)(uintptr_t)ptr;
    return !reject_writeback;
}
'''
if 'bool dma_failed, psram_tx_only;' in m.s:
    shim += '#define TEST_PSRAM_ONLY 1\n'
registers = r'''
static u32 poll_register(u8 *reg) {
    if (reg == gdma_regs + GDMA_OUT_STATUS) {
        assert(readl(gdma_regs + GDMA_OUT_LINK) & GDMA_OUT_START);
        prefill_checked = true;
        writel(prefill_error ? GDMA_OUT_ERROR : prefill_done ? GDMA_TX_DONE : 0,
               gdma_regs + GDMA_OUT_RAW);
        return prefill_timeout || prefill_error || prefill_done ? 0 :
            FIELD_PREP(GDMA_OUT_FIFO_L3_COUNT, GDMA_OUT_FIFO_L3_DEPTH);
    }
    return readl(reg);
}
static u32 esp32_spi_read(struct esp32_spi *spi, int off) {
    jiffies++; return *(u32 *)(spi->regs+off);
}
static void esp32_spi_write(struct esp32_spi *spi, int off, u32 value) {
    if (off == SPI_DMA_INT_CLR_REG) {
        *(u32 *)(spi->regs+SPI_DMA_INT_RAW_REG) &= ~value; return;
    }
    *(u32 *)(spi->regs+off)=value;
    if (off != SPI_CMD_REG || stuck || (fail_after && commands>=fail_after)) return;
    *(u32 *)(spi->regs+off)=0;
    if (value != SPI_USR) return;
    commands++;
    if (!missing_done) *(u32 *)(spi->regs+SPI_DMA_INT_RAW_REG) |= SPI_TRANS_DONE_INT;
    if (!(readl(spi->regs+SPI_DMA_CONF_REG)&SPI_DMA_TX_ENA)) {
        assert(readl(spi->regs+SPI_DMA_CONF_REG)==0); return;
    }
    assert(prefill_checked && !prefill_timeout && !prefill_error);
#ifdef TEST_MSPI_LOCK
    assert(esp32_mspi_access_lock);
#endif
    prefill_checked = false;
    assert((readl(spi->regs+SPI_DMA_CONF_REG)&SPI_DMA_MASTER_FLAGS)==SPI_DMA_MASTER_FLAGS);
    assert(!(readl(spi->regs+SPI_DMA_INT_RAW_REG)&SPI_DMA_FIFO_ERRORS));
    assert((readl(spi->gdma+GDMA_IN_CONF0)&GDMA_IN_BURST)==GDMA_IN_BURST);
    assert((readl(spi->gdma+GDMA_OUT_CONF0)&GDMA_OUT_BURST)==GDMA_OUT_BURST);
    assert((readl(spi->regs+SPI_DMA_INT_ENA_REG)&SPI_DMA_FIFO_ERRORS)==SPI_DMA_FIFO_ERRORS);
    u32 control=readl(spi->dma_sram+GDMA_TX_DESC);
    unsigned len=FIELD_GET(GDMA_LENGTH,control);
    assert(len && len<=4092 && len==FIELD_GET(GDMA_SIZE,control));
    u32 tx_addr = spi->dma_phys + GDMA_TX_BUF;
    u32 tail_addr = spi->dma_phys + GDMA_RX_BUF;
    unsigned max_head = GDMA_MAX_BYTES;
#ifdef CONFIG_XTENSA_SMP_ESP32
    if (psram_addr) {
        assert(FIELD_GET(GDMA_OUT_EXT_MEM_BLOCK, readl(spi->gdma + GDMA_OUT_CONF1))
               == GDMA_OUT_EXT_MEM_32B);
        tx_addr = psram_addr;
        tail_addr = psram_addr + len;
        max_head = GDMA_PSRAM_DESC_BYTES;
        psram_addr = 0;
    }
#endif
    unsigned next = readl(spi->dma_sram+GDMA_TX_DESC+8), tail = 0;
    assert(control & GDMA_OWNER);
    assert(!!(control & GDMA_DESC_EOF) == !next);
    if (next) {
        assert(next == spi->dma_phys + GDMA_TX_DESC2);
        assert(!(readl(spi->regs+SPI_DMA_CONF_REG) & SPI_DMA_RX_ENA));
        assert(len == max_head);
        u32 desc = readl(spi->dma_sram + GDMA_TX_DESC2);
        tail = FIELD_GET(GDMA_LENGTH, desc);
        assert(tail && tail <= GDMA_MAX_BYTES && tail == FIELD_GET(GDMA_SIZE, desc));
        assert((desc & (GDMA_OWNER | GDMA_DESC_EOF)) == (GDMA_OWNER | GDMA_DESC_EOF));
        assert(readl(spi->dma_sram + GDMA_TX_DESC2 + 4) == tail_addr);
        assert(readl(spi->dma_sram + GDMA_TX_DESC2 + 8) == 0);
        if (!held_tail_owner)
            writel(desc & ~GDMA_OWNER, spi->dma_sram + GDMA_TX_DESC2);
    }
    assert(FIELD_GET(SPI_MS_DATA_BITLEN, readl(spi->regs + SPI_MS_DLEN_REG)) + 1
           == (len + tail) * 8);
    assert(readl(spi->dma_sram+GDMA_TX_DESC+4)==tx_addr);
    assert(readl(spi->gdma+GDMA_OUT_LINK)==(((spi->dma_phys+GDMA_TX_DESC)&GDMA_LINK_ADDR)|GDMA_OUT_START));
    assert(!(readl(spi->gdma+GDMA_IN_CONF0)&BIT(4))); /* SPI, never memcpy mode */
    assert(readl(spi->regs+SPI_DMA_INT_ENA_REG)&SPI_TRANS_DONE_INT);
    dma_chunks++;
    if (readl(spi->regs+SPI_DMA_CONF_REG)&SPI_DMA_RX_ENA) {
        u32 rx=readl(spi->dma_sram+GDMA_RX_DESC);
        assert(FIELD_GET(GDMA_SIZE,rx)==len && FIELD_GET(GDMA_LENGTH,rx)==0);
        assert(rx&GDMA_OWNER && !(rx&GDMA_DESC_EOF));
        assert(readl(spi->dma_sram+GDMA_RX_DESC+4)==spi->dma_phys+GDMA_RX_BUF);
        assert(readl(spi->gdma+GDMA_IN_LINK)==(((spi->dma_phys+GDMA_RX_DESC)&GDMA_LINK_ADDR)|GDMA_IN_START));
        assert(GDMA_TX_BUF+len<=GDMA_RX_BUF);
        memcpy(spi->dma_sram+GDMA_RX_BUF,spi->dma_sram+GDMA_TX_BUF,len);
        writel(FIELD_PREP(GDMA_SIZE,len)|FIELD_PREP(GDMA_LENGTH,len-bad_rx_length),spi->dma_sram+GDMA_RX_DESC);
        writel((drop_eof || drop_rx_eof)?0:GDMA_RX_EOF,spi->gdma+GDMA_IN_RAW);
    }
    /* Reproduce hardware log: OUT_DONE=1 with no OUT_TOTAL_EOF. */
    writel((control & ~(GDMA_OWNER | GDMA_LENGTH)) |
           (held_tx_owner?GDMA_OWNER:0) |
           FIELD_PREP(GDMA_LENGTH,len-bad_tx_length),spi->dma_sram+GDMA_TX_DESC);
    writel((descriptor_error?GDMA_OUT_ERROR:0) | (drop_eof?0:BIT(0)),spi->gdma+GDMA_OUT_RAW);
    if (inject_fifo_error) {
        *(u32 *)(spi->regs+SPI_DMA_INT_RAW_REG) |= inject_fifo_error;
        *(u32 *)(spi->regs+SPI_DMA_INT_RAW_REG) &= ~SPI_TRANS_DONE_INT;
        *(u32 *)(spi->regs+SPI_CMD_REG)=SPI_USR; /* stalled master */
    }
    if (!drop_irq) spi->done=1;
}
'''
callbacks='\n'.join(m.function(n) for n in (
    'esp32_spi_init','esp32_spi_prepare_message','esp32_spi_set_cs',
    'esp32_spi_wait_bit','esp32_spi_clock','esp32_spi_prepare_transfer',
    'esp32_spi_start_transfer','esp32_spi_wait','esp32_spi_dma_reset',
    'esp32_spi_dma_desc','esp32_spi_dma_hw_init','esp32_spi_dma_transfer','esp32_spi_transfer_one'))
extra = r'''
    stuck=false; missing_done=false;
    u32 gdma[1024]={0}, sram[(GDMA_SRAM_SIZE+8)/4]={0};
    spi.gdma=(u8 *)gdma; spi.dma_sram=(u8 *)sram; spi.dma_phys=0x3fccc700;
    gdma_regs = spi.gdma;
    assert(esp32_spi_dma_hw_init(&spi)==-EIO);
    writel(GDMA_DATE_VALUE,spi.gdma+GDMA_DATE);
    assert(esp32_spi_dma_hw_init(&spi)==0);
    assert(readl(spi.gdma+GDMA_MISC_CONF)&GDMA_CLOCK_EN);
    assert(readl(spi.gdma+GDMA_IN_PERI)==0 && readl(spi.gdma+GDMA_OUT_PERI)==0);
    puts("PASS DMA: internal clock enabled, hardware identity checked, SPI2 selected");
    u8 tx_dma[9002],rx_dma[9002];
    for(unsigned i=0;i<sizeof(tx_dma);i++) tx_dma[i]=(u8)(i*19+7);
    unsigned sizes[]={64,512,4092,4096,8192,9000};
    for(unsigned k=0;k<sizeof(sizes)/sizeof(*sizes);k++) {
        memset(rx_dma,0,sizeof(rx_dma)); rx_dma[0]=0xa5; rx_dma[sizes[k]+1]=0x5a;
        t.len=sizes[k]; t.tx_buf=tx_dma+1; t.rx_buf=rx_dma+1;
        unsigned before=dma_chunks;
        assert(esp32_spi_transfer_one(&host,&dev,&t)==0);
        assert(dma_chunks-before==(t.len+4091)/4092);
        assert(memcmp(tx_dma+1,rx_dma+1,t.len)==0 && rx_dma[0]==0xa5 && rx_dma[t.len+1]==0x5a);
        t.tx_buf=NULL;
        assert(esp32_spi_transfer_one(&host,&dev,&t)==0);
        for(unsigned i=1;i<=t.len;i++) assert(rx_dma[i]==0xff);
        t.tx_buf=tx_dma+1; t.rx_buf=NULL;
        before=dma_chunks;
        assert(esp32_spi_transfer_one(&host,&dev,&t)==0);
        assert(dma_chunks-before==(t.len+8183)/8184);
    }
    t.len=7; t.tx_buf=tx_dma; t.rx_buf=rx_dma;
    unsigned old_chunks=dma_chunks;
    assert(esp32_spi_transfer_one(&host,&dev,&t)==0 && dma_chunks==old_chunks);
    assert(memcmp(tx_dma,rx_dma,7)==0 && readl(spi.regs+SPI_DMA_CONF_REG)==0);
    t.len=512;
    assert(esp32_spi_transfer_one(&host,&dev,&t)==0 && dma_chunks==old_chunks+1);
    assert(memcmp(tx_dma,rx_dma,512)==0);
    puts("PASS DMA: disjoint SRAM, descriptor bounds, multi-chunk payloads and DMA/PIO/DMA transitions");
    t.len=512; t.tx_buf=tx_dma; t.rx_buf=rx_dma;
    assert(irq_syncs==0);
    drop_irq=true;
    assert(esp32_spi_transfer_one(&host,&dev,&t)==-ETIMEDOUT);
    assert(irq_syncs==1);
    assert(readl(spi.regs+SPI_DMA_INT_ENA_REG)==0 && readl(spi.regs+SPI_DMA_CONF_REG)==0);
    assert(spi.dma_failed);
    unsigned chunks_before=dma_chunks;
    drop_irq=false;
    assert(esp32_spi_transfer_one(&host,&dev,&t)==0);
    assert(dma_chunks==chunks_before && memcmp(tx_dma,rx_dma,t.len)==0);
    puts("PASS: failing DMA returns error, subsequent request uses PIO without replaying failed data");
    spi.dma_failed=false; descriptor_error=true;
    assert(esp32_spi_transfer_one(&host,&dev,&t)==-EIO);
    spi.dma_failed=false; descriptor_error=false; bad_rx_length=true;
    assert(esp32_spi_transfer_one(&host,&dev,&t)==-EIO);
    spi.dma_failed=false; bad_rx_length=false; drop_eof=true;
    assert(esp32_spi_transfer_one(&host,&dev,&t)==-ETIMEDOUT);
    spi.dma_failed=false; drop_eof=false; drop_rx_eof=true;
    assert(esp32_spi_transfer_one(&host,&dev,&t)==-ETIMEDOUT);
    spi.dma_failed=false; drop_rx_eof=false; held_tx_owner=true;
    assert(esp32_spi_transfer_one(&host,&dev,&t)==-EIO);
    spi.dma_failed=false; held_tx_owner=false; bad_tx_length=true;
    assert(esp32_spi_transfer_one(&host,&dev,&t)==-EIO);
    spi.dma_failed=false; bad_tx_length=false;
    assert(esp32_spi_transfer_one(&host,&dev,&t)==0);
    assert(memcmp(tx_dma,rx_dma,t.len)==0);
    puts("PASS DMA: OUT_DONE without total EOF; lost IRQ, TX ownership/length, short RX, missing TX done/RX EOF, errors and recovery");
    unsigned bytes_before=spi.dma_bytes, success_before=spi.dma_chunks;
    *(u32 *)(spi.regs+SPI_DMA_INT_RAW_REG)|=SPI_DMA_FIFO_ERRORS;
    assert(esp32_spi_transfer_one(&host,&dev,&t)==0); /* stale error cleared */
    assert(spi.dma_bytes==bytes_before+t.len && spi.dma_chunks==success_before+1);
    for(unsigned mask=1;mask<=2;mask++) {
        unsigned errors_before=spi.dma_errors, bytes=spi.dma_bytes;
        inject_fifo_error=mask;
        assert(esp32_spi_transfer_one(&host,&dev,&t)==-EIO);
        assert(spi.dma_errors==errors_before+1 && spi.dma_bytes==bytes);
        assert(spi.dma_failed && readl(spi.regs+SPI_DMA_INT_ENA_REG)==0);
        spi.dma_failed=false; inject_fifo_error=0;
    }
    assert(esp32_spi_transfer_one(&host,&dev,&t)==0);
    puts("PASS DMA: stale FIFO errors cleared, fresh TX underrun/RX overrun fail a stalled master, burst configuration and successful-byte/error counters");

    t.rx_buf = NULL;
    t.len = 7680; /* Sixteen 240-pixel RGB565 lines. */
    t.speed_hz = 20000000;
    dev.mode = SPI_CPOL | SPI_CPHA;
    bytes_before = spi.dma_bytes;
    success_before = spi.dma_chunks;
    u32 setup_before = spi.dma_setup_us, prefill_before = spi.dma_prefill_us;
    u32 wait_before = spi.dma_wait_us, finish_before = spi.dma_finish_us;
    for (unsigned y = 0; y < 240; y += 16) {
        assert(esp32_spi_transfer_one(&host,&dev,&t)==0);
        assert(memcmp(tx_dma, spi.dma_sram + GDMA_TX_BUF, GDMA_MAX_BYTES) == 0);
        assert(memcmp(tx_dma + GDMA_MAX_BYTES, spi.dma_sram + GDMA_RX_BUF,
                      t.len - GDMA_MAX_BYTES) == 0);
    }
    assert(spi.dma_bytes - bytes_before == 115200 && spi.dma_chunks - success_before == 15);
    assert(spi.dma_sck_hz == 20000000);
    assert(spi.dma_setup_us - setup_before == 15 && spi.dma_prefill_us - prefill_before == 15);
    assert(spi.dma_wait_us - wait_before == 15 && spi.dma_finish_us - finish_before == 15);
    puts("PASS DMA: 240x240 RGB565 frame uses 15 chained SPI transactions");
    bytes_before = spi.dma_bytes;
    held_tail_owner = true;
    assert(esp32_spi_transfer_one(&host,&dev,&t)==-ETIMEDOUT);
    assert(spi.dma_failed && spi.dma_bytes == bytes_before);
    held_tail_owner = false;
    spi.dma_failed = false;

    unsigned commands_before = commands;
    prefill_timeout = true;
    assert(esp32_spi_transfer_one(&host,&dev,&t)==-ETIMEDOUT);
    assert(spi.dma_failed && commands == commands_before);
    prefill_timeout = false;
    spi.dma_failed = false;
    prefill_error = true;
    assert(esp32_spi_transfer_one(&host,&dev,&t)==-EIO);
    assert(spi.dma_failed && commands == commands_before);
    prefill_error = false;
    spi.dma_failed = false;
    prefill_done = true;
    t.len = 64;
    assert(esp32_spi_transfer_one(&host,&dev,&t)==0);
    puts("PASS DMA: SPI waits for TX FIFO or descriptor completion, and stays idle on prefill failure");
#ifdef CONFIG_XTENSA_SMP_ESP32
    static _Alignas(64) u8 pixels[7680];
    memset(pixels, 0xab, sizeof(pixels));
    memset(spi.dma_sram + GDMA_TX_BUF, 0x63, GDMA_MAX_BYTES);
    memset(spi.dma_sram + GDMA_RX_BUF, 0x63, GDMA_MAX_BYTES);
    prefill_done = false;
    psram_tx = true;
    t.tx_buf = pixels;
    t.rx_buf = NULL;
    t.len = sizeof(pixels);
    assert(esp32_spi_transfer_one(&host,&dev,&t)==0);
    assert(writebacks==1 && spi.psram_chunks==1 && spi.psram_bytes==sizeof(pixels));
    assert(spi.dma_sram[GDMA_TX_BUF]==0x63 && spi.dma_sram[GDMA_RX_BUF]==0x63);

    t.tx_buf = pixels + 1;
    t.len = sizeof(pixels) - 64;
    assert(esp32_spi_transfer_one(&host,&dev,&t)==0);
    assert(writebacks==1 && spi.psram_fallbacks==1 && spi.psram_chunks==1);
    assert(spi.dma_sram[GDMA_TX_BUF]==0xab && spi.dma_sram[GDMA_RX_BUF]==0xab);

    t.tx_buf = pixels;
    t.len = sizeof(pixels);
    reject_writeback = true;
    assert(esp32_spi_transfer_one(&host,&dev,&t)==0);
    assert(writebacks==2 && spi.psram_fallbacks==2 && spi.psram_errors==0);
    reject_writeback = false;

    held_tail_owner = true;
    assert(esp32_spi_transfer_one(&host,&dev,&t)==-ETIMEDOUT);
    held_tail_owner = false;
    assert(!psram_tx && !spi.dma_failed && spi.psram_errors==1);
    assert(esp32_spi_transfer_one(&host,&dev,&t)==0);
    assert(writebacks==3 && spi.psram_chunks==1 && !spi.dma_failed);
    puts("PASS DMA: direct PSRAM descriptor addresses, SRAM fallback and recovery");
#ifdef TEST_PSRAM_ONLY
    static _Alignas(64) u8 stage[2 * GDMA_PSRAM_DESC_BYTES];
    spi.psram_tx_only = true;
    spi.psram_stage = stage;
    memset(spi.dma_sram + GDMA_TX_BUF, 0x63, GDMA_MAX_BYTES);
    t.tx_buf = pixels + 1;
    t.len = 1;
    assert(esp32_spi_transfer_one(&host, &dev, &t) == 0);
    assert(stage[0] == 0xab && stage[1] == 0 && spi.psram_staged == 1);
    assert(spi.psram_bytes == sizeof(pixels) + 1);
    assert(spi.dma_sram[GDMA_TX_BUF] == 0x63 && spi.psram_fallbacks == 2);

    t.tx_buf = pixels + 1;
    t.len = 7678;
    assert(esp32_spi_transfer_one(&host, &dev, &t) == 0);
    assert(stage[7677] == 0xab && stage[7678] == 0 && spi.psram_staged == 2);
    assert(spi.dma_sram[GDMA_TX_BUF] == 0x63 && spi.psram_fallbacks == 2);

    held_tail_owner = true;
    assert(esp32_spi_transfer_one(&host, &dev, &t) == -ETIMEDOUT);
    held_tail_owner = false;
    assert(!spi.dma_failed && spi.psram_tx_only && spi.psram_errors == 2);
    assert(esp32_spi_transfer_one(&host, &dev, &t) == 0);
    assert(spi.psram_staged == 3 && spi.psram_fallbacks == 2);
    assert(spi.dma_sram[GDMA_TX_BUF] == 0x63);
    t.rx_buf = pixels;
    assert(esp32_spi_transfer_one(&host, &dev, &t) == -EINVAL);
    puts("PASS DMA: strict TX uses PSRAM for commands, odd lengths and recovery");
#endif
#endif
'''
tests=m.tests.rsplit('}',1)[0]+extra+'}\n'
with tempfile.TemporaryDirectory(prefix='esp32-spi-dma-test-') as tmp:
    binary=str(Path(tmp)/'dma-test')
    subprocess.run(['cc','-std=gnu17','-Wall','-Wextra','-Werror','-Wno-unused-parameter',
                    '-fsanitize=address,undefined','-x','c','-','-o',binary],
                   input=shim+constants+'\n'+registers+callbacks+tests,text=True,check=True)
    subprocess.run([binary],check=True)
