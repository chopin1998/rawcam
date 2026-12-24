#include "camera.h"
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

#define VEYE(id,bus,cif) {id,"IMX462M","mvcam " bus "-003b",cif,"/dev/i2c-" bus,1920,1080,10,2560}
#define SONY(id,bus,cif) {id,"IMX585M","imx585 " bus "-001a",cif,NULL,3840,2160,12,5888}
#define PORT(id,bus,cif) {VEYE(id,bus,cif), SONY(id,bus,cif)}
static const Slot profiles[SLOT_COUNT][2] = {
    PORT("csi0","5","rkcif-mipi-lvds"),
    PORT("csi1","4","rkcif-mipi-lvds1"),
    PORT("csi3","8","rkcif-mipi-lvds3"),
};

Slot slots[SLOT_COUNT];

void slots_reset(void)
{
    for (int i=0;i<SLOT_COUNT;i++) {
        slots[i]=profiles[i][0];
        slots[i].entity="";
        slots[i].model="offline";
    }
}

bool slot_match(const char *cif, const char *entity)
{
    for (int i=0;i<SLOT_COUNT;i++) {
        if (strcmp(cif,profiles[i][0].cif)) continue;
        for (int j=0;j<2;j++) {
            if (strcmp(entity,profiles[i][j].entity)) continue;
            slots[i]=profiles[i][j];
            return true;
        }
    }
    return false;
}

/* Freeze formats before allocating per-port shared buffers. No I2C probing. */
void slots_detect(void)
{
    slots_reset();
    for (int i=0;i<64;i++) {
        char path[64];
        snprintf(path,sizeof path,"/dev/media%d",i);
        int fd=open(path,O_RDONLY|O_CLOEXEC);
        if (fd<0) continue;
        struct media_device_info info={0};
        if (!xio(fd,MEDIA_IOC_DEVICE_INFO,&info) && !strcmp(info.driver,"rkcif")) {
            struct media_entity_desc e={0};
            while ((e.id |= MEDIA_ENT_ID_FLAG_NEXT), !xio(fd,MEDIA_IOC_ENUM_ENTITIES,&e))
                if (slot_match(info.model,e.name)) break;
        }
        close(fd);
    }
}

int pair_position(int index)
{
    int pos=0;
    for (int i=0;i<SLOT_COUNT;i++) {
        if (!slots[i].entity[0] || !slots[i].bus) continue;
        if (i==index) return pos<2 ? pos : -1;
        pos++;
    }
    return -1;
}

int main_tile(void)
{
    for (int i=0;i<SLOT_COUNT;i++)
        if (!slots[i].bus) return i;
    return 0;
}
