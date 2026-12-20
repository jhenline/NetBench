/*
 * Read-only SMART helper for WD USB enclosures.
 *
 * WD bridges often expose SMART through SCSI RECEIVE DIAGNOSTIC RESULTS on an
 * SES LUN. This helper only sends INQUIRY and RECEIVE DIAGNOSTIC RESULTS.
 * It never sends erase, password, sleep, power-off, or write commands.
 */

#include <CoreFoundation/CoreFoundation.h>
#include <IOKit/IOCFPlugIn.h>
#include <IOKit/IOKitLib.h>
#include <IOKit/scsi/SCSITaskLib.h>
#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define PAGE_SMART_STATUS 0x84
#define PAGE_SMART_TABLE 0x85
#define SMART_TABLE_LEN 512
#define INQUIRY_LEN 96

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

static CFTypeRef copy_prop(io_service_t service, CFStringRef key) {
    return IORegistryEntrySearchCFProperty(
        service, kIOServicePlane, key, kCFAllocatorDefault,
        kIORegistryIterateRecursively | kIORegistryIterateParents);
}

static int copy_string_prop(io_service_t service, CFStringRef key, char *out, size_t out_size) {
    CFTypeRef ref = copy_prop(service, key);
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
    size_t start = 0;
    while (out[start] && isspace((unsigned char)out[start])) {
        start++;
    }
    if (start) {
        memmove(out, out + start, strlen(out + start) + 1);
    }
    size_t len = strlen(out);
    while (len && isspace((unsigned char)out[len - 1])) {
        out[--len] = '\0';
    }
    return 1;
}

static int copy_int_prop(io_service_t service, CFStringRef key, int fallback) {
    CFTypeRef ref = IORegistryEntryCreateCFProperty(service, key, kCFAllocatorDefault, 0);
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

static int is_wd_vendor(const char *vendor) {
    return strcmp(vendor, "WD") == 0 || strcmp(vendor, "WDC") == 0 ||
           strstr(vendor, "Western Digital") != NULL;
}

static int bsd_name_under(io_service_t nub, char *out, size_t out_size) {
    io_iterator_t iter;
    if (IORegistryEntryCreateIterator(nub, kIOServicePlane, kIORegistryIterateRecursively, &iter) !=
        KERN_SUCCESS) {
        return 0;
    }
    io_service_t child;
    int found = 0;
    while (!found && (child = IOIteratorNext(iter)) != IO_OBJECT_NULL) {
        if (IOObjectConformsTo(child, "IOMedia")) {
            CFTypeRef whole_ref = IORegistryEntryCreateCFProperty(child, CFSTR("Whole"), kCFAllocatorDefault, 0);
            int whole = whole_ref && CFGetTypeID(whole_ref) == CFBooleanGetTypeID() &&
                        CFBooleanGetValue((CFBooleanRef)whole_ref);
            if (whole_ref) {
                CFRelease(whole_ref);
            }
            if (whole) {
                CFTypeRef bsd_ref = IORegistryEntryCreateCFProperty(child, CFSTR("BSD Name"), kCFAllocatorDefault, 0);
                if (bsd_ref && CFGetTypeID(bsd_ref) == CFStringGetTypeID()) {
                    found = CFStringGetCString((CFStringRef)bsd_ref, out, (CFIndex)out_size, kCFStringEncodingUTF8);
                }
                if (bsd_ref) {
                    CFRelease(bsd_ref);
                }
            }
        }
        IOObjectRelease(child);
    }
    IOObjectRelease(iter);
    return found;
}

static uint64_t parent_id(io_service_t service) {
    io_registry_entry_t parent = IO_OBJECT_NULL;
    if (IORegistryEntryGetParentEntry(service, kIOServicePlane, &parent) != KERN_SUCCESS) {
        return 0;
    }
    uint64_t ident = 0;
    IORegistryEntryGetRegistryEntryID(parent, &ident);
    IOObjectRelease(parent);
    return ident;
}

typedef struct {
    io_service_t service;
    char vendor[64];
    char product[64];
    char bsd[32];
    int type;
    int lun;
    int ses;
    uint64_t parent;
} WDNub;

static int load_nub(io_service_t service, WDNub *nub) {
    memset(nub, 0, sizeof(*nub));
    if (!copy_string_prop(service, CFSTR("Vendor Identification"), nub->vendor, sizeof(nub->vendor))) {
        return 0;
    }
    if (!is_wd_vendor(nub->vendor)) {
        return 0;
    }
    copy_string_prop(service, CFSTR("Product Identification"), nub->product, sizeof(nub->product));
    nub->type = copy_int_prop(service, CFSTR("Peripheral Device Type"), -1);
    nub->lun = copy_int_prop(service, CFSTR("SCSI Logical Unit Number"), -1);
    nub->ses = (nub->type == 13) || (strstr(nub->product, "SES") != NULL);
    nub->parent = parent_id(service);
    bsd_name_under(service, nub->bsd, sizeof(nub->bsd));
    nub->service = service;
    IOObjectRetain(service);
    return 1;
}

static int send_cdb(SCSITaskDeviceInterface **dev, unsigned char *cdb, unsigned char cdb_size,
                    void *buffer, unsigned int buffer_size, SCSITaskStatus *status_out,
                    unsigned long long *transferred_out, char *error, size_t error_size) {
    SCSITaskInterface **task = (*dev)->CreateSCSITask(dev);
    if (!task) {
        snprintf(error, error_size, "CreateSCSITask failed");
        return 0;
    }
    (*task)->SetCommandDescriptorBlock(task, cdb, cdb_size);
    if (buffer && buffer_size) {
        IOVirtualRange range = {.address = (IOVirtualAddress)buffer, .length = buffer_size};
        (*task)->SetScatterGatherEntries(task, &range, 1, buffer_size, kSCSIDataTransfer_FromTargetToInitiator);
    } else {
        (*task)->SetScatterGatherEntries(task, NULL, 0, 0, kSCSIDataTransfer_NoDataTransfer);
    }
    (*task)->SetTimeoutDuration(task, 8000);

    SCSI_Sense_Data sense;
    memset(&sense, 0, sizeof(sense));
    SCSITaskStatus status = 0;
    UInt64 transferred = 0;
    IOReturn result = (*task)->ExecuteTaskSync(task, &sense, &status, &transferred);
    (*task)->Release(task);

    if (status_out) {
        *status_out = status;
    }
    if (transferred_out) {
        *transferred_out = transferred;
    }
    if (result != kIOReturnSuccess) {
        snprintf(error, error_size, "SCSI transport failed (IOKit 0x%08x)", result);
        return 0;
    }
    if (status != kSCSITaskStatus_GOOD) {
        snprintf(error, error_size, "SCSI status 0x%02x sense %02x/%02x/%02x", status,
                 sense.SENSE_KEY & 0x0F, sense.ADDITIONAL_SENSE_CODE,
                 sense.ADDITIONAL_SENSE_CODE_QUALIFIER);
        return 0;
    }
    return 1;
}

static int receive_diagnostic(SCSITaskDeviceInterface **dev, unsigned char page, void *buffer,
                              unsigned int size, unsigned long long *transferred, char *error,
                              size_t error_size) {
    unsigned char cdb[6] = {0};
    cdb[0] = 0x1C; /* RECEIVE DIAGNOSTIC RESULTS */
    cdb[1] = 0x01; /* PCV */
    cdb[2] = page;
    cdb[3] = (unsigned char)((size >> 8) & 0xFF);
    cdb[4] = (unsigned char)(size & 0xFF);
    return send_cdb(dev, cdb, kSCSICDBSize_6Byte, buffer, size, NULL, transferred, error, error_size);
}

static int inquiry(SCSITaskDeviceInterface **dev, void *buffer, unsigned int size, char *error,
                   size_t error_size) {
    unsigned char cdb[6] = {0};
    cdb[0] = 0x12;
    cdb[4] = (unsigned char)size;
    return send_cdb(dev, cdb, kSCSICDBSize_6Byte, buffer, size, NULL, NULL, error, error_size);
}

static SCSITaskDeviceInterface **open_nub(io_service_t service, char *error, size_t error_size) {
    IOCFPlugInInterface **plugin = NULL;
    SInt32 score = 0;
    IOReturn kr = IOCreatePlugInInterfaceForService(
        service, kIOSCSITaskDeviceUserClientTypeID, kIOCFPlugInInterfaceID, &plugin, &score);
    if (kr != kIOReturnSuccess || !plugin) {
        snprintf(error, error_size, "Cannot open SCSI user client (IOKit 0x%08x)", kr);
        return NULL;
    }
    SCSITaskDeviceInterface **dev = NULL;
    HRESULT query = (*plugin)->QueryInterface(
        plugin, CFUUIDGetUUIDBytes(kIOSCSITaskDeviceInterfaceID), (LPVOID *)&dev);
    (*plugin)->Release(plugin);
    if (query != S_OK || !dev) {
        snprintf(error, error_size, "SCSI task interface is not available");
        return NULL;
    }
    kr = (*dev)->ObtainExclusiveAccess(dev);
    if (kr != kIOReturnSuccess) {
        snprintf(error, error_size, "Cannot get exclusive SCSI access (IOKit 0x%08x)", kr);
        (*dev)->Release(dev);
        return NULL;
    }
    return dev;
}

static void close_nub(SCSITaskDeviceInterface **dev) {
    if (!dev) {
        return;
    }
    (*dev)->ReleaseExclusiveAccess(dev);
    (*dev)->Release(dev);
}

static void fail_json(const char *error, const WDNub *nub) {
    char escaped[256];
    json_escape(error, escaped, sizeof(escaped));
    printf("{\"ok\":false,\"error\":\"%s\"", escaped);
    if (nub) {
        char vendor[80], product[80], bsd[40];
        json_escape(nub->vendor, vendor, sizeof(vendor));
        json_escape(nub->product, product, sizeof(product));
        json_escape(nub->bsd, bsd, sizeof(bsd));
        printf(",\"vendor\":\"%s\",\"product\":\"%s\",\"bsd\":\"%s\",\"lun\":%d,\"device_type\":%d,\"ses\":%s",
               vendor, product, bsd, nub->lun, nub->type, nub->ses ? "true" : "false");
    }
    printf("}\n");
}

int main(int argc, char **argv) {
    const char *want_bsd = NULL;
    int probe = 0;
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--disk") == 0 && i + 1 < argc) {
            want_bsd = argv[++i];
            if (strncmp(want_bsd, "/dev/", 5) == 0) {
                want_bsd += 5;
            }
            if (strncmp(want_bsd, "rdisk", 5) == 0) {
                want_bsd += 1;
            }
        } else if (strcmp(argv[i], "--probe") == 0) {
            probe = 1;
        } else if (strcmp(argv[i], "--help") == 0) {
            fprintf(stderr, "Usage: wd_smart [--disk diskN] [--probe]\n");
            return 2;
        }
    }

    io_iterator_t iter;
    CFMutableDictionaryRef match = IOServiceMatching("IOSCSIPeripheralDeviceNub");
    if (IOServiceGetMatchingServices(kIOMainPortDefault, match, &iter) != KERN_SUCCESS) {
        fail_json("Could not list SCSI devices", NULL);
        return 1;
    }

    WDNub nubs[16];
    int count = 0;
    io_service_t service;
    while ((service = IOIteratorNext(iter)) != IO_OBJECT_NULL) {
        if (count < 16 && load_nub(service, &nubs[count])) {
            count++;
        }
        IOObjectRelease(service);
    }
    IOObjectRelease(iter);

    if (count == 0) {
        fail_json("No WD SCSI device is attached", NULL);
        return 1;
    }

    int disk_index = -1;
    uint64_t want_parent = 0;
    if (want_bsd) {
        for (int i = 0; i < count; i++) {
            if (nubs[i].bsd[0] && strcmp(nubs[i].bsd, want_bsd) == 0) {
                disk_index = i;
                want_parent = nubs[i].parent;
                break;
            }
        }
        if (disk_index < 0) {
            fail_json("That disk is not a WD USB device", NULL);
            return 1;
        }
    }

    int chosen = -1;
    for (int i = 0; i < count; i++) {
        if (!nubs[i].ses) {
            continue;
        }
        if (want_parent && nubs[i].parent != want_parent) {
            continue;
        }
        chosen = i;
        break;
    }
    if (chosen < 0) {
        chosen = disk_index >= 0 ? disk_index : 0;
    }

    WDNub *nub = &nubs[chosen];
    char error[256] = {0};
    SCSITaskDeviceInterface **dev = open_nub(nub->service, error, sizeof(error));
    if (!dev) {
        fail_json(error, nub);
        for (int i = 0; i < count; i++) {
            IOObjectRelease(nubs[i].service);
        }
        return 1;
    }

    unsigned char inquiry_buf[INQUIRY_LEN];
    unsigned char status_buf[64];
    unsigned char table_buf[SMART_TABLE_LEN];
    memset(inquiry_buf, 0, sizeof(inquiry_buf));
    memset(status_buf, 0, sizeof(status_buf));
    memset(table_buf, 0, sizeof(table_buf));

    char inquiry_error[256] = {0};
    char status_error[256] = {0};
    char table_error[256] = {0};
    unsigned long long status_len = 0;
    unsigned long long table_len = 0;
    int inquiry_ok = inquiry(dev, inquiry_buf, sizeof(inquiry_buf), inquiry_error, sizeof(inquiry_error));
    int status_ok = receive_diagnostic(dev, PAGE_SMART_STATUS, status_buf, sizeof(status_buf),
                                       &status_len, status_error, sizeof(status_error));
    int table_ok = receive_diagnostic(dev, PAGE_SMART_TABLE, table_buf, sizeof(table_buf),
                                      &table_len, table_error, sizeof(table_error));
    close_nub(dev);

    if (!table_ok) {
        fail_json(table_error[0] ? table_error : "SMART diagnostic page 0x85 was not returned", nub);
        for (int i = 0; i < count; i++) {
            IOObjectRelease(nubs[i].service);
        }
        return 1;
    }

    char vendor[80], product[80], bsd[40];
    json_escape(nub->vendor, vendor, sizeof(vendor));
    json_escape(nub->product, product, sizeof(product));
    json_escape(nub->bsd[0] ? nub->bsd : (disk_index >= 0 ? nubs[disk_index].bsd : ""), bsd, sizeof(bsd));
    printf("{\"ok\":true,\"vendor\":\"%s\",\"product\":\"%s\",\"bsd\":\"%s\",\"lun\":%d,\"device_type\":%d,\"ses\":%s",
           vendor, product, bsd, nub->lun, nub->type, nub->ses ? "true" : "false");
    printf(",\"page85_len\":%llu,\"page85\":\"", table_len);
    print_hex(table_buf, table_len > SMART_TABLE_LEN ? SMART_TABLE_LEN : (size_t)table_len);
    printf("\"");
    if (status_ok) {
        printf(",\"page84_len\":%llu,\"page84\":\"", status_len);
        print_hex(status_buf, status_len > sizeof(status_buf) ? sizeof(status_buf) : (size_t)status_len);
        printf("\"");
    } else if (probe) {
        char escaped[256];
        json_escape(status_error, escaped, sizeof(escaped));
        printf(",\"page84_error\":\"%s\"", escaped);
    }
    if (inquiry_ok) {
        printf(",\"inquiry\":\"");
        print_hex(inquiry_buf, sizeof(inquiry_buf));
        printf("\"");
    } else if (probe) {
        char escaped[256];
        json_escape(inquiry_error, escaped, sizeof(escaped));
        printf(",\"inquiry_error\":\"%s\"", escaped);
    }
    printf("}\n");

    for (int i = 0; i < count; i++) {
        IOObjectRelease(nubs[i].service);
    }
    return 0;
}
