/*
 * Read-only USB raw SMART probe for the WD Elements enclosure.
 *
 * Captures the USB device with IOUSBHost, speaks Bulk-Only Transport, and
 * sends only INQUIRY, REQUEST SENSE, SAT IDENTIFY / SMART reads, and WD
 * diagnostic pages 0x84/0x85. It never sends writes, erase, self-tests, or
 * firmware commands. The disk must already be unmounted. Root is required
 * for DeviceCapture.
 */

#import <Foundation/Foundation.h>
#import <IOKit/IOKitLib.h>
#import <IOUSBHost/IOUSBHost.h>

#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#define CBW_SIGNATURE 0x43425355u
#define CSW_SIGNATURE 0x53425355u
#define CBW_LEN 31
#define CSW_LEN 13
#define INQUIRY_LEN 96
#define SENSE_LEN 18
#define ATA_SECTOR 512
#define WD_USB_VENDOR 0x1058
#define WD_ELEMENTS_PRODUCT 0x2621

#define SAT_IDENTIFY 0xEC
#define SAT_SMART 0xB0
#define SMART_READ_DATA 0xD0
#define SMART_READ_THRESHOLDS 0xD1
#define SMART_RETURN_STATUS 0xDA
#define SMART_LBA_MID 0x4F
#define SMART_LBA_HIGH 0xC2

typedef struct {
    io_service_t media;
    io_service_t usb;
    char bsd[32];
    char mount[256];
    char usb_product[64];
    char usb_serial[64];
    int vendor_id;
    int product_id;
} Target;

typedef struct {
    IOUSBHostDevice *device;
    IOUSBHostInterface *interface;
    IOUSBHostPipe *in_pipe;
    IOUSBHostPipe *out_pipe;
    uint8_t iface_number;
    uint8_t in_addr;
    uint8_t out_addr;
    uint32_t tag;
} BotSession;

static void json_escape(const char *text, char *out, size_t out_size) {
    size_t n = 0;
    if (!text) {
        out[0] = '\0';
        return;
    }
    for (; *text && n + 2 < out_size; text++) {
        unsigned char ch = (unsigned char)*text;
        if (ch == '"' || ch == '\\') {
            if (n + 3 >= out_size) {
                break;
            }
            out[n++] = '\\';
            out[n++] = (char)ch;
        } else if (ch < 0x20) {
            continue;
        } else {
            out[n++] = (char)ch;
        }
    }
    out[n] = '\0';
}

static void print_hex(const unsigned char *buf, size_t len) {
    for (size_t i = 0; i < len; i++) {
        printf("%02x", buf[i]);
    }
}

static void trim_copy(const char *src, char *out, size_t out_size) {
    if (!src) {
        out[0] = '\0';
        return;
    }
    while (*src && isspace((unsigned char)*src)) {
        src++;
    }
    snprintf(out, out_size, "%s", src);
    size_t len = strlen(out);
    while (len && isspace((unsigned char)out[len - 1])) {
        out[--len] = '\0';
    }
}

static int copy_string_prop(io_service_t service, CFStringRef key, char *out, size_t out_size) {
    CFTypeRef ref = IORegistryEntrySearchCFProperty(
        service, kIOServicePlane, key, kCFAllocatorDefault,
        kIORegistryIterateRecursively | kIORegistryIterateParents);
    if (!ref) {
        out[0] = '\0';
        return 0;
    }
    int ok = 0;
    if (CFGetTypeID(ref) == CFStringGetTypeID()) {
        ok = CFStringGetCString((CFStringRef)ref, out, (CFIndex)out_size, kCFStringEncodingUTF8);
    }
    CFRelease(ref);
    if (!ok) {
        out[0] = '\0';
        return 0;
    }
    trim_copy(out, out, out_size);
    return 1;
}

static int copy_int_prop(io_service_t service, CFStringRef key, int fallback) {
    CFTypeRef ref = IORegistryEntrySearchCFProperty(
        service, kIOServicePlane, key, kCFAllocatorDefault,
        kIORegistryIterateRecursively | kIORegistryIterateParents);
    if (!ref) {
        return fallback;
    }
    int value = fallback;
    if (CFGetTypeID(ref) == CFNumberGetTypeID()) {
        CFNumberGetValue((CFNumberRef)ref, kCFNumberIntType, &value);
    }
    CFRelease(ref);
    return value;
}

static int copy_local_string(io_service_t service, CFStringRef key, char *out, size_t out_size) {
    CFTypeRef ref = IORegistryEntryCreateCFProperty(service, key, kCFAllocatorDefault, 0);
    if (!ref) {
        out[0] = '\0';
        return 0;
    }
    int ok = 0;
    if (CFGetTypeID(ref) == CFStringGetTypeID()) {
        ok = CFStringGetCString((CFStringRef)ref, out, (CFIndex)out_size, kCFStringEncodingUTF8);
    }
    CFRelease(ref);
    if (!ok) {
        out[0] = '\0';
    }
    return ok;
}

static int media_is_whole(io_service_t media) {
    CFTypeRef ref = IORegistryEntryCreateCFProperty(media, CFSTR("Whole"), kCFAllocatorDefault, 0);
    int whole = ref && CFGetTypeID(ref) == CFBooleanGetTypeID() && CFBooleanGetValue((CFBooleanRef)ref);
    if (ref) {
        CFRelease(ref);
    }
    return whole;
}

static io_service_t copy_parent(io_service_t service) {
    io_registry_entry_t parent = IO_OBJECT_NULL;
    if (IORegistryEntryGetParentEntry(service, kIOServicePlane, &parent) != KERN_SUCCESS) {
        return IO_OBJECT_NULL;
    }
    return parent;
}

static io_service_t find_usb_device(io_service_t start) {
    io_service_t current = start;
    IOObjectRetain(current);
    while (current != IO_OBJECT_NULL) {
        if (IOObjectConformsTo(current, "IOUSBHostDevice")) {
            return current;
        }
        io_service_t parent = copy_parent(current);
        IOObjectRelease(current);
        current = parent;
    }
    return IO_OBJECT_NULL;
}

static io_service_t find_media_by_bsd(const char *bsd) {
    CFMutableDictionaryRef match = IOServiceMatching("IOMedia");
    if (!match) {
        return IO_OBJECT_NULL;
    }
    CFStringRef name = CFStringCreateWithCString(kCFAllocatorDefault, bsd, kCFStringEncodingUTF8);
    CFDictionarySetValue(match, CFSTR("BSD Name"), name);
    CFRelease(name);
    io_iterator_t iter = IO_OBJECT_NULL;
    if (IOServiceGetMatchingServices(kIOMainPortDefault, match, &iter) != KERN_SUCCESS) {
        return IO_OBJECT_NULL;
    }
    io_service_t found = IO_OBJECT_NULL;
    io_service_t media;
    while ((media = IOIteratorNext(iter)) != IO_OBJECT_NULL) {
        if (!found && media_is_whole(media)) {
            found = media;
        } else {
            IOObjectRelease(media);
        }
    }
    IOObjectRelease(iter);
    return found;
}

static int child_mount_point(io_service_t whole, char *out, size_t out_size) {
    io_iterator_t iter = IO_OBJECT_NULL;
    if (IORegistryEntryCreateIterator(whole, kIOServicePlane, kIORegistryIterateRecursively, &iter) !=
        KERN_SUCCESS) {
        return 0;
    }
    io_service_t child;
    int mounted = 0;
    while (!mounted && (child = IOIteratorNext(iter)) != IO_OBJECT_NULL) {
        if (IOObjectConformsTo(child, "IOMedia")) {
            if (copy_local_string(child, CFSTR("Mount Point"), out, out_size) && out[0]) {
                mounted = 1;
            }
        }
        IOObjectRelease(child);
    }
    IOObjectRelease(iter);
    if (!mounted) {
        out[0] = '\0';
    }
    return mounted;
}

static void whole_bsd_name(const char *input, char *out, size_t out_size) {
    const char *name = input;
    if (strncmp(name, "/dev/", 5) == 0) {
        name += 5;
    }
    if (strncmp(name, "rdisk", 5) == 0) {
        name += 1;
    }
    snprintf(out, out_size, "%s", name);
    if (strncmp(out, "disk", 4) == 0) {
        char *slice = strchr(out + 4, 's');
        if (slice) {
            *slice = '\0';
        }
    }
}

static int is_elements_target(const Target *target) {
    if (target->vendor_id == WD_USB_VENDOR && target->product_id == WD_ELEMENTS_PRODUCT) {
        return 1;
    }
    return strstr(target->usb_product, "Elements 2621") != NULL;
}

static int load_target(const char *want_bsd, Target *target, char *error, size_t error_size) {
    memset(target, 0, sizeof(*target));
    whole_bsd_name(want_bsd, target->bsd, sizeof(target->bsd));
    target->media = find_media_by_bsd(target->bsd);
    if (target->media == IO_OBJECT_NULL) {
        snprintf(error, error_size, "Whole disk %s was not found", target->bsd);
        return 0;
    }
    target->usb = find_usb_device(target->media);
    if (target->usb == IO_OBJECT_NULL) {
        snprintf(error, error_size, "No USB device is behind %s", target->bsd);
        return 0;
    }
    copy_string_prop(target->usb, CFSTR("USB Product Name"), target->usb_product, sizeof(target->usb_product));
    if (!target->usb_product[0]) {
        copy_string_prop(target->usb, CFSTR("kUSBProductString"), target->usb_product, sizeof(target->usb_product));
    }
    copy_string_prop(target->usb, CFSTR("USB Serial Number"), target->usb_serial, sizeof(target->usb_serial));
    if (!target->usb_serial[0]) {
        copy_string_prop(target->usb, CFSTR("kUSBSerialNumberString"), target->usb_serial, sizeof(target->usb_serial));
    }
    target->vendor_id = copy_int_prop(target->usb, CFSTR("idVendor"), -1);
    target->product_id = copy_int_prop(target->usb, CFSTR("idProduct"), -1);
    if (!is_elements_target(target)) {
        snprintf(error, error_size, "%s is not the WD Elements 2621", target->bsd);
        return 0;
    }
    child_mount_point(target->media, target->mount, sizeof(target->mount));
    return 1;
}

static void release_target(Target *target) {
    if (target->usb != IO_OBJECT_NULL) {
        IOObjectRelease(target->usb);
        target->usb = IO_OBJECT_NULL;
    }
    if (target->media != IO_OBJECT_NULL) {
        IOObjectRelease(target->media);
        target->media = IO_OBJECT_NULL;
    }
}

static NSString *ns_error(NSError *error, const char *fallback) {
    if (error) {
        return [NSString stringWithFormat:@"%@ (0x%08x)", error.localizedDescription ?: @"USB error",
                                          (unsigned)error.code];
    }
    return [NSString stringWithUTF8String:fallback];
}

static int is_stall(NSError *error) {
    if (!error) {
        return 0;
    }
    IOReturn code = (IOReturn)error.code;
    return code == kUSBHostReturnPipeStalled || code == kIOReturnNotResponding;
}

static int sat_allowed(const unsigned char *cdb, unsigned char cdb_len) {
    if (cdb_len != 16 || cdb[0] != 0x85) {
        return 0;
    }
    unsigned char command = cdb[14];
    unsigned char feature = cdb[4];
    if (command == SAT_IDENTIFY) {
        return 1;
    }
    if (command == SAT_SMART &&
        (feature == SMART_READ_DATA || feature == SMART_READ_THRESHOLDS || feature == SMART_RETURN_STATUS)) {
        return 1;
    }
    return 0;
}

static int scsi_allowed(const unsigned char *cdb, unsigned char cdb_len) {
    if (cdb_len == 6 && cdb[0] == 0x12) {
        return 1;
    }
    if (cdb_len == 6 && cdb[0] == 0x03) {
        return 1;
    }
    if (cdb_len == 6 && cdb[0] == 0x1C && (cdb[1] & 0x01) && (cdb[2] == 0x84 || cdb[2] == 0x85)) {
        return 1;
    }
    return sat_allowed(cdb, cdb_len);
}

static NSMutableData *io_buffer(IOUSBHostObject *host, NSUInteger capacity) {
    NSError *error = nil;
    NSMutableData *data = [host ioDataWithCapacity:capacity error:&error];
    if (!data) {
        data = [NSMutableData dataWithLength:capacity];
    }
    return data;
}

static int bulk_transfer(IOUSBHostPipe *pipe, NSMutableData *data, NSTimeInterval timeout,
                         NSUInteger *transferred, NSError **error) {
    NSUInteger n = 0;
    BOOL ok = [pipe sendIORequestWithData:data bytesTransferred:&n completionTimeout:timeout error:error];
    if (transferred) {
        *transferred = n;
    }
    return ok ? 1 : 0;
}

static void bot_reset_recovery(BotSession *session) {
    IOUSBDeviceRequest reset = {
        .bmRequestType = 0x21,
        .bRequest = 0xFF,
        .wValue = 0,
        .wIndex = session->iface_number,
        .wLength = 0,
    };
    NSError *error = nil;
    [session->interface sendDeviceRequest:reset error:&error];
    error = nil;
    [session->in_pipe clearStallWithError:&error];
    error = nil;
    [session->out_pipe clearStallWithError:&error];
}

static int bot_command(BotSession *session, const unsigned char *cdb, unsigned char cdb_len,
                       unsigned char *data, unsigned int data_len, int data_in,
                       unsigned int *got_out, unsigned char *csw_status, char *error, size_t error_size) {
    if (!scsi_allowed(cdb, cdb_len)) {
        snprintf(error, error_size, "Refusing a command that is not on the read-only allowlist");
        return 0;
    }
    session->tag++;
    unsigned char cbw[CBW_LEN];
    memset(cbw, 0, sizeof(cbw));
    cbw[0] = 0x55;
    cbw[1] = 0x53;
    cbw[2] = 0x42;
    cbw[3] = 0x43;
    cbw[4] = (unsigned char)(session->tag & 0xFF);
    cbw[5] = (unsigned char)((session->tag >> 8) & 0xFF);
    cbw[6] = (unsigned char)((session->tag >> 16) & 0xFF);
    cbw[7] = (unsigned char)((session->tag >> 24) & 0xFF);
    cbw[8] = (unsigned char)(data_len & 0xFF);
    cbw[9] = (unsigned char)((data_len >> 8) & 0xFF);
    cbw[10] = (unsigned char)((data_len >> 16) & 0xFF);
    cbw[11] = (unsigned char)((data_len >> 24) & 0xFF);
    cbw[12] = (data_len && data_in) ? 0x80 : 0x00;
    cbw[13] = 0;
    cbw[14] = cdb_len;
    memcpy(cbw + 15, cdb, cdb_len);

    NSMutableData *cbw_data = io_buffer(session->interface, CBW_LEN);
    memcpy(cbw_data.mutableBytes, cbw, CBW_LEN);
    NSError *nserr = nil;
    NSUInteger transferred = 0;
    if (!bulk_transfer(session->out_pipe, cbw_data, 5.0, &transferred, &nserr) || transferred != CBW_LEN) {
        bot_reset_recovery(session);
        snprintf(error, error_size, "BOT CBW failed: %s", ns_error(nserr, "short CBW").UTF8String);
        return 0;
    }

    unsigned int got = 0;
    if (data_len && data_in && data) {
        NSMutableData *payload = io_buffer(session->interface, data_len);
        memset(payload.mutableBytes, 0, data_len);
        nserr = nil;
        transferred = 0;
        if (!bulk_transfer(session->in_pipe, payload, 30.0, &transferred, &nserr)) {
            if (is_stall(nserr)) {
                NSError *clear_error = nil;
                [session->in_pipe clearStallWithError:&clear_error];
            } else {
                bot_reset_recovery(session);
                snprintf(error, error_size, "BOT data-in failed: %s", ns_error(nserr, "data-in error").UTF8String);
                return 0;
            }
        }
        got = (unsigned int)transferred;
        if (got > data_len) {
            got = data_len;
        }
        memcpy(data, payload.bytes, got);
    }

    unsigned char csw[CSW_LEN];
    memset(csw, 0, sizeof(csw));
    NSMutableData *csw_data = io_buffer(session->interface, CSW_LEN);
    nserr = nil;
    transferred = 0;
    if (!bulk_transfer(session->in_pipe, csw_data, 15.0, &transferred, &nserr)) {
        if (is_stall(nserr)) {
            NSError *clear_error = nil;
            [session->in_pipe clearStallWithError:&clear_error];
            nserr = nil;
            transferred = 0;
            memset(csw_data.mutableBytes, 0, CSW_LEN);
            if (!bulk_transfer(session->in_pipe, csw_data, 15.0, &transferred, &nserr)) {
                bot_reset_recovery(session);
                snprintf(error, error_size, "BOT CSW failed: %s", ns_error(nserr, "CSW error").UTF8String);
                return 0;
            }
        } else {
            bot_reset_recovery(session);
            snprintf(error, error_size, "BOT CSW failed: %s", ns_error(nserr, "CSW error").UTF8String);
            return 0;
        }
    }
    if (transferred < CSW_LEN) {
        bot_reset_recovery(session);
        snprintf(error, error_size, "BOT CSW was short (%lu bytes)", (unsigned long)transferred);
        return 0;
    }
    memcpy(csw, csw_data.bytes, CSW_LEN);
    uint32_t signature = (uint32_t)csw[0] | ((uint32_t)csw[1] << 8) | ((uint32_t)csw[2] << 16) | ((uint32_t)csw[3] << 24);
    uint32_t tag = (uint32_t)csw[4] | ((uint32_t)csw[5] << 8) | ((uint32_t)csw[6] << 16) | ((uint32_t)csw[7] << 24);
    if (signature != CSW_SIGNATURE || tag != session->tag) {
        bot_reset_recovery(session);
        snprintf(error, error_size, "BOT CSW signature or tag mismatch");
        return 0;
    }
    if (got_out) {
        *got_out = got;
    }
    if (csw_status) {
        *csw_status = csw[12];
    }
    if (csw[12] == 0) {
        return 1;
    }
    if (csw[12] == 1) {
        snprintf(error, error_size, "SCSI command failed");
        return 0;
    }
    bot_reset_recovery(session);
    snprintf(error, error_size, "BOT phase error");
    return 0;
}

static int request_sense(BotSession *session, unsigned char *sense, char *error, size_t error_size) {
    unsigned char cdb[6] = {0x03, 0, 0, 0, SENSE_LEN, 0};
    unsigned int got = 0;
    unsigned char status = 0;
    memset(sense, 0, SENSE_LEN);
    return bot_command(session, cdb, 6, sense, SENSE_LEN, 1, &got, &status, error, error_size);
}

static void format_sense(const unsigned char *sense, char *out, size_t out_size) {
    if ((sense[0] & 0x7F) == 0x70 || (sense[0] & 0x7F) == 0x71) {
        snprintf(out, out_size, "sense %x/%02x/%02x", sense[2] & 0x0F, sense[12], sense[13]);
        return;
    }
    snprintf(out, out_size, "sense unavailable");
}

static int scsi_read(BotSession *session, const unsigned char *cdb, unsigned char cdb_len,
                     unsigned char *data, unsigned int data_len, unsigned int *got_out,
                     char *error, size_t error_size) {
    unsigned char status = 0;
    unsigned int got = 0;
    if (bot_command(session, cdb, cdb_len, data, data_len, data_len ? 1 : 0, &got, &status, error, error_size)) {
        if (got_out) {
            *got_out = got;
        }
        if (data_len && got < data_len) {
            snprintf(error, error_size, "Short read: %u of %u bytes", got, data_len);
            return 0;
        }
        return 1;
    }
    if (strcmp(error, "SCSI command failed") == 0) {
        unsigned char sense[SENSE_LEN];
        char sense_error[128] = {0};
        char sense_text[64];
        if (request_sense(session, sense, sense_error, sizeof(sense_error))) {
            format_sense(sense, sense_text, sizeof(sense_text));
            snprintf(error, error_size, "SCSI command failed (%s)", sense_text);
        }
    }
    return 0;
}

static void fill_sat_cdb(unsigned char *cdb, unsigned char protocol, unsigned char flags,
                         unsigned char feature, unsigned char count, unsigned char lba_low,
                         unsigned char lba_mid, unsigned char lba_high, unsigned char command) {
    memset(cdb, 0, 16);
    cdb[0] = 0x85;
    cdb[1] = (unsigned char)(protocol << 1);
    cdb[2] = flags;
    cdb[4] = feature;
    cdb[6] = count;
    cdb[8] = lba_low;
    cdb[10] = lba_mid;
    cdb[12] = lba_high;
    cdb[14] = command;
}

static int sat_read(BotSession *session, unsigned char feature, unsigned char command,
                    unsigned char lba_low, unsigned char lba_mid, unsigned char lba_high,
                    unsigned char *data, char *error, size_t error_size) {
    unsigned char cdb[16];
    fill_sat_cdb(cdb, 4, 0x0E, feature, 1, lba_low, lba_mid, lba_high, command);
    return scsi_read(session, cdb, 16, data, ATA_SECTOR, NULL, error, error_size);
}

static int sat_return_status(BotSession *session, unsigned char *sense, char *error, size_t error_size) {
    unsigned char cdb[16];
    fill_sat_cdb(cdb, 3, 0x20, SMART_RETURN_STATUS, 0, 0, SMART_LBA_MID, SMART_LBA_HIGH, SAT_SMART);
    unsigned char status = 0;
    char command_error[256] = {0};
    int ok = bot_command(session, cdb, 16, NULL, 0, 0, NULL, &status, command_error, sizeof(command_error));
    char sense_error[128] = {0};
    if (!request_sense(session, sense, sense_error, sizeof(sense_error))) {
        snprintf(error, error_size, "%s", ok ? "SMART RETURN STATUS sense was not returned" : command_error);
        return 0;
    }
    return 1;
}

static int receive_diagnostic(BotSession *session, unsigned char page, unsigned char *data,
                              unsigned int size, unsigned int *got, char *error, size_t error_size) {
    unsigned char cdb[6] = {0x1C, 0x01, page, (unsigned char)((size >> 8) & 0xFF), (unsigned char)(size & 0xFF), 0};
    return scsi_read(session, cdb, 6, data, size, got, error, error_size);
}

static void ata_string(const unsigned char *identify, int start_word, int words, char *out, size_t out_size) {
    size_t n = 0;
    for (int i = 0; i < words && n + 2 < out_size; i++) {
        unsigned char hi = identify[(start_word + i) * 2];
        unsigned char lo = identify[(start_word + i) * 2 + 1];
        out[n++] = (char)lo;
        if (n + 1 < out_size) {
            out[n++] = (char)hi;
        }
    }
    out[n] = '\0';
    trim_copy(out, out, out_size);
}

static int checksum_ok(const unsigned char *sector) {
    unsigned int sum = 0;
    for (int i = 0; i < ATA_SECTOR; i++) {
        sum += sector[i];
    }
    return (sum & 0xFF) == 0;
}

static unsigned long long attr_raw(const unsigned char *table, unsigned char ident) {
    for (int i = 0; i < 30; i++) {
        const unsigned char *entry = table + 2 + i * 12;
        if (entry[0] == ident) {
            unsigned long long raw = 0;
            for (int b = 0; b < 6; b++) {
                raw |= ((unsigned long long)entry[5 + b]) << (8 * b);
            }
            return raw;
        }
    }
    return 0;
}

static int attr_present(const unsigned char *table, unsigned char ident) {
    for (int i = 0; i < 30; i++) {
        if (table[2 + i * 12] == ident) {
            return 1;
        }
    }
    return 0;
}

static const char *health_from_sense(const unsigned char *sense) {
    unsigned char mid = 0;
    unsigned char high = 0;
    if ((sense[0] & 0x7F) == 0x72 || (sense[0] & 0x7F) == 0x73) {
        /* Descriptor sense: look for ATA Status Return descriptor 0x09. */
        int offset = 8;
        int limit = 8 + sense[7];
        if (limit > SENSE_LEN) {
            limit = SENSE_LEN;
        }
        while (offset + 1 < limit) {
            int len = sense[offset + 1] + 2;
            if (sense[offset] == 0x09 && offset + 13 < SENSE_LEN) {
                mid = sense[offset + 9];
                high = sense[offset + 11];
                break;
            }
            if (len < 2) {
                break;
            }
            offset += len;
        }
    } else if ((sense[0] & 0x7F) == 0x70 || (sense[0] & 0x7F) == 0x71) {
        mid = sense[10];
        high = sense[11];
    }
    if (mid == 0x4F && high == 0xC2) {
        return "passed";
    }
    if (mid == 0xF4 && high == 0x2C) {
        return "failed";
    }
    return NULL;
}

static io_service_t find_interface_service(io_service_t usb) {
    io_iterator_t iter = IO_OBJECT_NULL;
    if (IORegistryEntryCreateIterator(usb, kIOServicePlane, kIORegistryIterateRecursively, &iter) != KERN_SUCCESS) {
        return IO_OBJECT_NULL;
    }
    io_service_t found = IO_OBJECT_NULL;
    io_service_t child;
    while ((child = IOIteratorNext(iter)) != IO_OBJECT_NULL) {
        if (!found && IOObjectConformsTo(child, "IOUSBHostInterface")) {
            int number = 0;
            CFTypeRef ref = IORegistryEntryCreateCFProperty(child, CFSTR("bInterfaceNumber"), kCFAllocatorDefault, 0);
            if (ref && CFGetTypeID(ref) == CFNumberGetTypeID()) {
                CFNumberGetValue((CFNumberRef)ref, kCFNumberIntType, &number);
            }
            if (ref) {
                CFRelease(ref);
            }
            int protocol = -1;
            ref = IORegistryEntryCreateCFProperty(child, CFSTR("bInterfaceProtocol"), kCFAllocatorDefault, 0);
            if (ref && CFGetTypeID(ref) == CFNumberGetTypeID()) {
                CFNumberGetValue((CFNumberRef)ref, kCFNumberIntType, &protocol);
            }
            if (ref) {
                CFRelease(ref);
            }
            if (number == 0 && (protocol == 0x50 || protocol < 0)) {
                found = child;
                continue;
            }
        }
        IOObjectRelease(child);
    }
    IOObjectRelease(iter);
    return found;
}

static int open_bot(Target *target, BotSession *session, char *error, size_t error_size) {
    session->device = nil;
    session->interface = nil;
    session->in_pipe = nil;
    session->out_pipe = nil;
    session->iface_number = 0;
    session->in_addr = 0;
    session->out_addr = 0;
    session->tag = 0;
    NSError *nserr = nil;
    session->device = [[IOUSBHostDevice alloc] initWithIOService:target->usb
                                                        options:IOUSBHostObjectInitOptionsDeviceCapture
                                                          queue:nil
                                                          error:&nserr
                                                interestHandler:nil];
    if (!session->device) {
        snprintf(error, error_size, "USB DeviceCapture failed: %s",
                 ns_error(nserr, "capture requires root and an unmounted disk").UTF8String);
        return 0;
    }

    nserr = nil;
    [session->device configureWithValue:0 matchInterfaces:NO error:&nserr];
    nserr = nil;
    if (![session->device configureWithValue:1 matchInterfaces:NO error:&nserr]) {
        snprintf(error, error_size, "Could not recreate the USB interface: %s",
                 ns_error(nserr, "configure failed").UTF8String);
        return 0;
    }

    io_service_t usb_service = session->device.ioService;
    io_service_t iface_service = IO_OBJECT_NULL;
    for (int i = 0; i < 50 && iface_service == IO_OBJECT_NULL; i++) {
        iface_service = find_interface_service(usb_service != IO_OBJECT_NULL ? usb_service : target->usb);
        if (iface_service == IO_OBJECT_NULL) {
            usleep(100000);
        }
    }
    if (iface_service == IO_OBJECT_NULL) {
        snprintf(error, error_size, "USB mass-storage interface did not reappear after capture");
        return 0;
    }

    NSError *last_error = nil;
    for (int attempt = 0; attempt < 20 && !session->interface; attempt++) {
        if (attempt > 0) {
            IOObjectRelease(iface_service);
            iface_service = IO_OBJECT_NULL;
            usb_service = session->device.ioService;
            for (int i = 0; i < 20 && iface_service == IO_OBJECT_NULL; i++) {
                iface_service = find_interface_service(usb_service != IO_OBJECT_NULL ? usb_service : target->usb);
                if (iface_service == IO_OBJECT_NULL) {
                    usleep(100000);
                }
            }
            if (iface_service == IO_OBJECT_NULL) {
                break;
            }
        }
        nserr = nil;
        session->interface = [[IOUSBHostInterface alloc] initWithIOService:iface_service
                                                                 options:IOUSBHostObjectInitOptionsNone
                                                                   queue:nil
                                                                   error:&nserr
                                                         interestHandler:nil];
        if (!session->interface) {
            last_error = nserr;
            usleep(100000);
        }
    }
    if (!session->interface && iface_service != IO_OBJECT_NULL) {
        nserr = nil;
        session->interface = [[IOUSBHostInterface alloc] initWithIOService:iface_service
                                                                 options:IOUSBHostObjectInitOptionsDeviceCapture
                                                                   queue:nil
                                                                   error:&nserr
                                                         interestHandler:nil];
        if (!session->interface) {
            last_error = nserr ?: last_error;
        }
    }
    if (iface_service != IO_OBJECT_NULL) {
        IOObjectRelease(iface_service);
    }
    if (!session->interface) {
        IOReturn code = last_error ? (IOReturn)last_error.code : 0;
        if (code == kIOReturnInternalError) {
            snprintf(error, error_size,
                     "Could not open the USB interface: %s. macOS blocked IOUSBHostInterface",
                     ns_error(last_error, "interface open failed").UTF8String);
        } else {
            snprintf(error, error_size, "Could not open the USB interface: %s",
                     ns_error(last_error, "interface open failed").UTF8String);
        }
        return 0;
    }

    const IOUSBInterfaceDescriptor *idesc = session->interface.interfaceDescriptor;
    if (!idesc || idesc->bInterfaceClass != 8 || idesc->bInterfaceProtocol != 0x50) {
        snprintf(error, error_size, "Captured interface is not USB BOT mass storage");
        return 0;
    }
    session->iface_number = idesc->bInterfaceNumber;

    const IOUSBConfigurationDescriptor *config = session->interface.configurationDescriptor;
    const IOUSBEndpointDescriptor *endpoint = NULL;
    while ((endpoint = IOUSBGetNextEndpointDescriptor(config, idesc, (const IOUSBDescriptorHeader *)endpoint)) != NULL) {
        if (IOUSBGetEndpointType(endpoint) != kIOUSBEndpointTypeBulk) {
            continue;
        }
        uint8_t address = IOUSBGetEndpointAddress(endpoint);
        NSError *pipe_error = nil;
        IOUSBHostPipe *pipe = [session->interface copyPipeWithAddress:address error:&pipe_error];
        if (!pipe) {
            continue;
        }
        if (address & 0x80) {
            session->in_pipe = pipe;
            session->in_addr = address;
        } else {
            session->out_pipe = pipe;
            session->out_addr = address;
        }
    }
    if (!session->in_pipe || !session->out_pipe) {
        snprintf(error, error_size, "BOT bulk IN/OUT pipes were not found");
        return 0;
    }
    return 1;
}

static void close_bot(BotSession *session) {
    session->in_pipe = nil;
    session->out_pipe = nil;
    if (session->interface) {
        [session->interface destroy];
        session->interface = nil;
    }
    if (session->device) {
        [session->device destroy];
        session->device = nil;
    }
}

static int wait_for_disk(const char *bsd, int seconds) {
    for (int i = 0; i < seconds * 10; i++) {
        io_service_t media = find_media_by_bsd(bsd);
        if (media != IO_OBJECT_NULL) {
            IOObjectRelease(media);
            return 1;
        }
        usleep(100000);
    }
    return 0;
}

static void print_fail(const char *error, const Target *target) {
    char escaped[512];
    json_escape(error, escaped, sizeof(escaped));
    printf("{\"ok\":false,\"error\":\"%s\"", escaped);
    if (target && target->bsd[0]) {
        char bsd[40], product[80], serial[80];
        json_escape(target->bsd, bsd, sizeof(bsd));
        json_escape(target->usb_product, product, sizeof(product));
        json_escape(target->usb_serial, serial, sizeof(serial));
        printf(",\"bsd\":\"%s\",\"usb_vendor\":%d,\"usb_product_id\":%d,\"usb_product\":\"%s\",\"usb_serial\":\"%s\"",
               bsd, target->vendor_id, target->product_id, product, serial);
        if (target->mount[0]) {
            char mount[280];
            json_escape(target->mount, mount, sizeof(mount));
            printf(",\"mounted\":\"%s\"", mount);
        }
    }
    printf("}\n");
}

int main(int argc, char **argv) {
    @autoreleasepool {
        const char *want_bsd = NULL;
        for (int i = 1; i < argc; i++) {
            if (strcmp(argv[i], "--disk") == 0 && i + 1 < argc) {
                want_bsd = argv[++i];
            } else if (strcmp(argv[i], "--help") == 0) {
                fprintf(stderr, "Usage: usb_smart --disk diskN\n");
                return 2;
            }
        }
        if (!want_bsd) {
            fprintf(stderr, "Usage: usb_smart --disk diskN\n");
            return 2;
        }
        if (geteuid() != 0) {
            print_fail("USB raw capture requires root", NULL);
            return 1;
        }

        Target target;
        char error[256] = {0};
        if (!load_target(want_bsd, &target, error, sizeof(error))) {
            print_fail(error, target.bsd[0] ? &target : NULL);
            release_target(&target);
            return 1;
        }
        if (target.mount[0]) {
            snprintf(error, sizeof(error), "Refusing capture while %s is mounted at %s", target.bsd, target.mount);
            print_fail(error, &target);
            release_target(&target);
            return 1;
        }

        BotSession session;
        unsigned char inquiry[INQUIRY_LEN];
        unsigned char identify[ATA_SECTOR];
        unsigned char smart[ATA_SECTOR];
        unsigned char thresholds[ATA_SECTOR];
        unsigned char sense[SENSE_LEN];
        unsigned char page84[64];
        unsigned char page85[ATA_SECTOR];
        memset(inquiry, 0, sizeof(inquiry));
        memset(identify, 0, sizeof(identify));
        memset(smart, 0, sizeof(smart));
        memset(thresholds, 0, sizeof(thresholds));
        memset(sense, 0, sizeof(sense));
        memset(page84, 0, sizeof(page84));
        memset(page85, 0, sizeof(page85));

        unsigned char inquiry_cdb[6] = {0x12, 0, 0, 0, INQUIRY_LEN, 0};
        char inquiry_error[256] = {0};
        char identify_error[256] = {0};
        char smart_error[256] = {0};
        char thresholds_error[256] = {0};
        char status_error[256] = {0};
        char page84_error[256] = {0};
        char page85_error[256] = {0};
        unsigned int page84_len = 0;
        unsigned int page85_len = 0;
        int inquiry_ok = 0;
        int identify_ok = 0;
        int smart_ok = 0;
        int thresholds_ok = 0;
        int status_ok = 0;
        int page84_ok = 0;
        int page85_ok = 0;
        int rematched = 0;

        @try {
            if (!open_bot(&target, &session, error, sizeof(error))) {
                close_bot(&session);
                wait_for_disk(target.bsd, 15);
                print_fail(error, &target);
                release_target(&target);
                return 1;
            }

            inquiry_ok = scsi_read(&session, inquiry_cdb, 6, inquiry, INQUIRY_LEN, NULL, inquiry_error, sizeof(inquiry_error));
            if (!inquiry_ok) {
                bot_reset_recovery(&session);
                inquiry_ok = scsi_read(&session, inquiry_cdb, 6, inquiry, INQUIRY_LEN, NULL, inquiry_error, sizeof(inquiry_error));
            }

            identify_ok = sat_read(&session, 0, SAT_IDENTIFY, 0, 0, 0, identify, identify_error, sizeof(identify_error));
            if (identify_ok) {
                smart_ok = sat_read(&session, SMART_READ_DATA, SAT_SMART, 0, SMART_LBA_MID, SMART_LBA_HIGH, smart,
                                    smart_error, sizeof(smart_error));
                thresholds_ok = sat_read(&session, SMART_READ_THRESHOLDS, SAT_SMART, 0, SMART_LBA_MID, SMART_LBA_HIGH,
                                         thresholds, thresholds_error, sizeof(thresholds_error));
                status_ok = sat_return_status(&session, sense, status_error, sizeof(status_error));
            } else {
                page84_ok = receive_diagnostic(&session, 0x84, page84, sizeof(page84), &page84_len, page84_error,
                                               sizeof(page84_error));
                page85_ok = receive_diagnostic(&session, 0x85, page85, sizeof(page85), &page85_len, page85_error,
                                               sizeof(page85_error));
            }
        } @catch (NSException *exception) {
            snprintf(error, sizeof(error), "USB capture aborted: %s", exception.reason.UTF8String ?: "exception");
            close_bot(&session);
            wait_for_disk(target.bsd, 15);
            print_fail(error, &target);
            release_target(&target);
            return 1;
        }

        close_bot(&session);
        rematched = wait_for_disk(target.bsd, 15);

        char model[48] = {0};
        char serial[32] = {0};
        char firmware[16] = {0};
        if (identify_ok) {
            ata_string(identify, 27, 20, model, sizeof(model));
            ata_string(identify, 10, 10, serial, sizeof(serial));
            ata_string(identify, 23, 4, firmware, sizeof(firmware));
        }
        const char *health = status_ok ? health_from_sense(sense) : NULL;
        int smart_checksum = smart_ok && checksum_ok(smart);
        int ok = (identify_ok && smart_ok && smart_checksum) || page85_ok;

        char bsd[40], product[80], usb_serial[80], model_e[64], serial_e[48], firmware_e[24];
        json_escape(target.bsd, bsd, sizeof(bsd));
        json_escape(target.usb_product, product, sizeof(product));
        json_escape(target.usb_serial, usb_serial, sizeof(usb_serial));
        json_escape(model, model_e, sizeof(model_e));
        json_escape(serial, serial_e, sizeof(serial_e));
        json_escape(firmware, firmware_e, sizeof(firmware_e));

        printf("{\"ok\":%s,\"bsd\":\"%s\",\"usb_vendor\":%d,\"usb_product_id\":%d,\"usb_product\":\"%s\",\"usb_serial\":\"%s\"",
               ok ? "true" : "false", bsd, target.vendor_id, target.product_id, product, usb_serial);
        printf(",\"protocol\":\"bot\",\"bot_in\":%u,\"bot_out\":%u,\"rematched\":%s",
               session.in_addr, session.out_addr, rematched ? "true" : "false");
        if (inquiry_ok) {
            char scsi_vendor[16] = {0};
            char scsi_product[24] = {0};
            memcpy(scsi_vendor, inquiry + 8, 8);
            memcpy(scsi_product, inquiry + 16, 16);
            trim_copy(scsi_vendor, scsi_vendor, sizeof(scsi_vendor));
            trim_copy(scsi_product, scsi_product, sizeof(scsi_product));
            char vendor_e[24], product_e[32];
            json_escape(scsi_vendor, vendor_e, sizeof(vendor_e));
            json_escape(scsi_product, product_e, sizeof(product_e));
            printf(",\"inquiry_vendor\":\"%s\",\"inquiry_product\":\"%s\"", vendor_e, product_e);
        } else {
            char escaped[256];
            json_escape(inquiry_error, escaped, sizeof(escaped));
            printf(",\"inquiry_error\":\"%s\"", escaped);
        }
        if (identify_ok) {
            printf(",\"identify_model\":\"%s\",\"identify_serial\":\"%s\",\"identify_firmware\":\"%s\"",
                   model_e, serial_e, firmware_e);
        } else {
            char escaped[256];
            json_escape(identify_error, escaped, sizeof(escaped));
            printf(",\"identify_error\":\"%s\"", escaped);
        }
        if (smart_ok) {
            printf(",\"smart_checksum\":%s,\"smart\":\"", smart_checksum ? "true" : "false");
            print_hex(smart, ATA_SECTOR);
            printf("\"");
            if (attr_present(smart, 9)) {
                printf(",\"power_on_hours\":%llu", attr_raw(smart, 9));
            }
            if (attr_present(smart, 5)) {
                printf(",\"reallocated_sectors\":%llu", attr_raw(smart, 5));
            }
            if (attr_present(smart, 197)) {
                printf(",\"pending_sectors\":%llu", attr_raw(smart, 197));
            }
            if (attr_present(smart, 198)) {
                printf(",\"uncorrectable_sectors\":%llu", attr_raw(smart, 198));
            }
            if (attr_present(smart, 199)) {
                printf(",\"crc_errors\":%llu", attr_raw(smart, 199));
            }
            if (attr_present(smart, 12)) {
                printf(",\"power_cycle_count\":%llu", attr_raw(smart, 12));
            }
        } else if (identify_ok) {
            char escaped[256];
            json_escape(smart_error, escaped, sizeof(escaped));
            printf(",\"smart_error\":\"%s\"", escaped);
        }
        if (thresholds_ok) {
            printf(",\"thresholds_checksum\":%s", checksum_ok(thresholds) ? "true" : "false");
        } else if (identify_ok && thresholds_error[0]) {
            char escaped[256];
            json_escape(thresholds_error, escaped, sizeof(escaped));
            printf(",\"thresholds_error\":\"%s\"", escaped);
        }
        if (health) {
            printf(",\"health\":\"%s\"", health);
        } else if (identify_ok && status_error[0]) {
            char escaped[256];
            json_escape(status_error, escaped, sizeof(escaped));
            printf(",\"health_error\":\"%s\"", escaped);
        }
        if (!identify_ok) {
            if (page85_ok) {
                printf(",\"page85_len\":%u,\"page85\":\"", page85_len);
                print_hex(page85, page85_len > ATA_SECTOR ? ATA_SECTOR : page85_len);
                printf("\"");
            } else {
                char escaped[256];
                json_escape(page85_error, escaped, sizeof(escaped));
                printf(",\"page85_error\":\"%s\"", escaped);
            }
            if (page84_ok) {
                printf(",\"page84_len\":%u,\"page84\":\"", page84_len);
                print_hex(page84, page84_len > sizeof(page84) ? sizeof(page84) : page84_len);
                printf("\"");
            } else if (page84_error[0]) {
                char escaped[256];
                json_escape(page84_error, escaped, sizeof(escaped));
                printf(",\"page84_error\":\"%s\"", escaped);
            }
        }
        if (!ok) {
            const char *fail = identify_error[0] ? identify_error : (smart_error[0] ? smart_error : page85_error);
            if (!fail[0]) {
                fail = "USB raw capture did not return SMART attributes";
            }
            char escaped[256];
            json_escape(fail, escaped, sizeof(escaped));
            printf(",\"error\":\"%s\"", escaped);
        }
        printf("}\n");
        release_target(&target);
        return ok ? 0 : 1;
    }
}
