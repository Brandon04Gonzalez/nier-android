#!/usr/bin/env python3
"""Compile production texel replay with a byte-accurate host Vulkan fixture.

Only Vulkan calls and upload allocation are replaced. The CPU reference applies
the queued writes chronologically and never calls the production planner. Run:

    python3 test_nvn_panvk_texel_transfer.py [--source-root /path/to/repository]

This checks transfer semantics and the number of encoded transfers. It does not
claim to execute the Android driver or reproduce its allocation failure.
"""
from pathlib import Path
import argparse
import os
import shutil
import subprocess
import tempfile


PREFIX = r'''
#include <algorithm>
#include <array>
#include <atomic>
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <map>
#include <memory>
#include <mutex>
#include <numeric>
#include <random>
#include <set>
#include <stdexcept>
#include <string>
#include <tuple>
#include <vector>
__HELPER_INCLUDES__
namespace nx { namespace plat {
static uint64_t monotonic_ns() { static uint64_t clock=0; return ++clock; }
}}
namespace nx::nvn {
using VkCommandBuffer = int;
using VkImage = uint64_t;
using VkBuffer = uint64_t;
using VkDeviceSize = uint64_t;
using VkImageLayout = uint32_t;
using VkImageAspectFlags = uint32_t;
constexpr uint32_t VK_IMAGE_LAYOUT_UNDEFINED=0, VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL=1;
constexpr uint32_t VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL=2, VK_IMAGE_LAYOUT_GENERAL=3;
constexpr uint32_t VK_IMAGE_VIEW_TYPE_2D=1, VK_IMAGE_VIEW_TYPE_3D=2, VK_IMAGE_VIEW_TYPE_CUBE_ARRAY=3, VK_IMAGE_VIEW_TYPE_2D_ARRAY=4;
constexpr uint32_t VK_IMAGE_ASPECT_COLOR_BIT=1, VK_IMAGE_ASPECT_DEPTH_BIT=2, VK_IMAGE_ASPECT_STENCIL_BIT=4;
constexpr uint32_t VK_FORMAT_R16G16B16A16_SFLOAT=0x29, VK_FORMAT_R8G8B8A8_UNORM=0x25;
constexpr uint32_t VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER=1, VK_ACCESS_TRANSFER_WRITE_BIT=1;
constexpr uint32_t VK_QUEUE_FAMILY_IGNORED=~0u, VK_REMAINING_MIP_LEVELS=~0u, VK_REMAINING_ARRAY_LAYERS=~0u;
constexpr uint32_t VK_PIPELINE_STAGE_TRANSFER_BIT=1;
struct VkImageSubresourceLayers { uint32_t aspectMask=0,mipLevel=0,baseArrayLayer=0,layerCount=0; };
struct VkImageSubresourceRange { uint32_t aspectMask,baseMipLevel,levelCount,baseArrayLayer,layerCount; };
struct VkOffset3D { int32_t x=0,y=0,z=0; };
struct VkExtent3D { uint32_t width=0,height=0,depth=0; };
struct VkBufferImageCopy {
    uint64_t bufferOffset=0; uint32_t bufferRowLength=0,bufferImageHeight=0;
    VkImageSubresourceLayers imageSubresource; VkOffset3D imageOffset; VkExtent3D imageExtent;
};
struct VkImageMemoryBarrier {
    uint32_t sType; const void* pNext=nullptr;
    uint32_t srcAccessMask=0,dstAccessMask=0,oldLayout=0,newLayout=0;
    uint32_t srcQueueFamilyIndex=0,dstQueueFamilyIndex=0; uint64_t image=0;
    VkImageSubresourceRange subresourceRange{};
};
struct Texture {
    struct TexelWrite {
        uint32_t level=0,x=0,y=0,z=0,w=0,h=0,d=1;
        std::vector<uint8_t> data;
    };
    uint32_t width=16,height=16,depth=384,levels=5,target=9,format=0x29,samples=1;
    std::atomic<bool> has_writes{false};
    std::vector<TexelWrite> writes;
};
struct CPU { uint64_t x[32]{}; };
struct ViewInfo { uint32_t base_level=0,levels=0,min_layer=0,layers=0; };
template<class T> static T* get(uint64_t object) { return reinterpret_cast<T*>(object); }
template<class T> static T ld(uint64_t address) { T out;std::memcpy(&out,reinterpret_cast<const void*>(address),sizeof(T));return out; }
static ViewInfo read_view(CPU&,uint64_t address) { return address?*reinterpret_cast<const ViewInfo*>(address):ViewInfo{}; }
struct GpuImage {
    uint64_t image=1; uint32_t width=16,height=16,depth=1,layers=384,levels=5;
    uint32_t view_type=VK_IMAGE_VIEW_TYPE_CUBE_ARRAY,format=VK_FORMAT_R16G16B16A16_SFLOAT;
    uint32_t aspect=VK_IMAGE_ASPECT_COLOR_BIT,layout=VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL;
    bool texels=false,alpha_from_r=false,hud=false,uw=false;
};
struct Upload { VkBuffer buffer=0; uint64_t offset=0; uint8_t* ptr=nullptr; };
static bool panvk_enabled=true;
bool is_panvk() { return panvk_enabled; }
static std::mutex registry_mutex;
static std::mutex& objects_lock() { return registry_mutex; }
template<class... A> static void log(const char*,A...) {}
static std::vector<VkBufferImageCopy> unordered_writes;
static bool check_order=false;
static void transition(VkCommandBuffer,GpuImage& img,uint32_t layout) {
    if(img.layout!=layout)unordered_writes.clear();
    img.layout=layout;
}
static void format_block(uint32_t f,uint32_t& bw,uint32_t& bh,uint32_t& bytes) {
    bw=bh=1; bytes=f==0x29?8:4;
}
static uint32_t vk_block_bytes(uint32_t f) { return f==0x29?8:4; }
static uint32_t vk_format(uint32_t f) { return f; }
static uint64_t allocation_count=0,copy_calls=0,copy_regions=0,barriers=0,upload_bytes=0;
static std::map<VkBuffer,std::vector<uint8_t>> buffers;
static std::vector<std::vector<uint8_t>> pixels;
static GpuImage* destination=nullptr;
static void require(bool ok,const std::string& what) { if(!ok) throw std::runtime_error(what); }
static Upload upload_alloc(uint64_t n,uint64_t alignment) {
    ++allocation_count;upload_bytes+=n;
    const uint64_t offset=(80+alignment-1)/alignment*alignment;
    auto& data=buffers[allocation_count];data.assign(offset+n,0xD7);
    return {allocation_count,offset,data.data()+offset};
}
static Upload upload(const void* p,uint64_t n,uint64_t alignment) {
    auto u=upload_alloc(n,alignment);std::memcpy(u.ptr,p,n);return u;
}
static bool overlap(uint32_t a,uint32_t n,uint32_t b,uint32_t m) {
    return uint64_t(a)<uint64_t(b)+m&&uint64_t(b)<uint64_t(a)+n;
}
static void p_vkCmdCopyBufferToImage(VkCommandBuffer,VkBuffer b,VkImage image,uint32_t layout,
                                    uint32_t count,const VkBufferImageCopy* regions) {
    require(destination&&image==destination->image,"wrong image handle");
    require(layout==VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL,"invalid destination layout");
    ++copy_calls;copy_regions+=count;
    auto& img=*destination;const auto& source=buffers.at(b);const uint32_t bpp=img.format==0x29?8:4;
    for(uint32_t i=0;i<count;++i) {
        const auto& r=regions[i];const auto& sub=r.imageSubresource;
        require(sub.aspectMask==img.aspect,"wrong aspect");
        require(sub.mipLevel<img.levels,"invalid mip");
        const uint32_t width=std::max(1u,img.width>>sub.mipLevel),height=std::max(1u,img.height>>sub.mipLevel);
        require(r.imageOffset.x>=0&&r.imageOffset.y>=0&&r.imageOffset.z==0,"invalid image offset");
        require(r.imageExtent.depth==1,"unexpected non-array transfer");
        require(r.imageExtent.width&&r.imageExtent.height&&sub.layerCount,"empty copy region");
        require(uint64_t(r.imageOffset.x)+r.imageExtent.width<=width&&uint64_t(r.imageOffset.y)+r.imageExtent.height<=height,"copy exceeded mip");
        require(uint64_t(sub.baseArrayLayer)+sub.layerCount<=img.layers,"copy exceeded array layers");
        require(r.bufferOffset%4==0,"unaligned Vulkan buffer offset");
        const uint32_t pitch=r.bufferRowLength?r.bufferRowLength:r.imageExtent.width;
        const uint32_t rows=r.bufferImageHeight?r.bufferImageHeight:r.imageExtent.height;
        if(check_order)for(const auto& prior:unordered_writes) {
            require(sub.mipLevel!=prior.imageSubresource.mipLevel||
                    !overlap(sub.baseArrayLayer,sub.layerCount,prior.imageSubresource.baseArrayLayer,prior.imageSubresource.layerCount)||
                    !overlap(r.imageOffset.x,r.imageExtent.width,prior.imageOffset.x,prior.imageExtent.width)||
                    !overlap(r.imageOffset.y,r.imageExtent.height,prior.imageOffset.y,prior.imageExtent.height),
                    "overlapping transfer writes have no intervening write dependency");
        }
        for(uint32_t j=0;j<i;++j) {
            const auto& prior=regions[j];
            require(sub.mipLevel!=prior.imageSubresource.mipLevel||
                    !overlap(sub.baseArrayLayer,sub.layerCount,prior.imageSubresource.baseArrayLayer,prior.imageSubresource.layerCount)||
                    !overlap(r.imageOffset.x,r.imageExtent.width,prior.imageOffset.x,prior.imageExtent.width)||
                    !overlap(r.imageOffset.y,r.imageExtent.height,prior.imageOffset.y,prior.imageExtent.height),
                    "overlapping destinations in a single unordered transfer call");
        }
        for(uint32_t layer=0;layer<sub.layerCount;++layer) for(uint32_t y=0;y<r.imageExtent.height;++y) {
            const uint64_t from=r.bufferOffset+(uint64_t(layer)*rows+y)*pitch*bpp;
            const uint64_t to=(uint64_t(r.imageOffset.y+y)*width+r.imageOffset.x)*bpp;
            const uint64_t bytes=uint64_t(r.imageExtent.width)*bpp;
            require(from+bytes<=source.size(),"copy reads past its upload allocation");
            auto& dest=pixels.at(sub.mipLevel*img.layers+sub.baseArrayLayer+layer);
            std::memcpy(dest.data()+to,source.data()+from,bytes);
        }
    }
    if(check_order)unordered_writes.insert(unordered_writes.end(),regions,regions+count);
}
static void p_vkCmdPipelineBarrier(VkCommandBuffer,uint32_t src_stage,uint32_t dst_stage,uint32_t,uint32_t,
                                  const void*,uint32_t,const void*,uint32_t count,const VkImageMemoryBarrier* image_barriers) {
    require((src_stage&VK_PIPELINE_STAGE_TRANSFER_BIT)&&(dst_stage&VK_PIPELINE_STAGE_TRANSFER_BIT),
            "write dependency does not cover transfer stages");
    require(count&&image_barriers,"write dependency lacks an image barrier");
    for(uint32_t i=0;i<count;++i) {
        const auto& b=image_barriers[i];
        require(b.image==destination->image&&(b.srcAccessMask&VK_ACCESS_TRANSFER_WRITE_BIT)&&
                (b.dstAccessMask&VK_ACCESS_TRANSFER_WRITE_BIT),"write dependency lacks transfer-write access");
        require(b.oldLayout==VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL&&b.newLayout==VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL,
                "write dependency unexpectedly changes the transfer layout");
        const auto& range=b.subresourceRange;
        for(const auto& w:unordered_writes) {
            const auto& sub=w.imageSubresource;
            require((range.aspectMask&sub.aspectMask)==sub.aspectMask&&range.baseMipLevel<=sub.mipLevel&&
                    (range.levelCount==VK_REMAINING_MIP_LEVELS||uint64_t(range.baseMipLevel)+range.levelCount>sub.mipLevel)&&
                    range.baseArrayLayer<=sub.baseArrayLayer&&
                    (range.layerCount==VK_REMAINING_ARRAY_LAYERS||uint64_t(range.baseArrayLayer)+range.layerCount>=uint64_t(sub.baseArrayLayer)+sub.layerCount),
                    "write dependency excludes a prior destination");
        }
    }
    ++barriers;unordered_writes.clear();
}
'''

SUFFIX = r'''
static Texture::TexelWrite make_write(uint32_t level,uint32_t layer,uint32_t width,uint32_t height,
                                     uint32_t seed,uint32_t bpp=8,uint32_t x=0,uint32_t y=0,uint32_t count=1) {
    Texture::TexelWrite w;w.level=level;w.z=layer;w.w=width;w.h=height;w.d=count;w.x=x;w.y=y;
    w.data.resize(uint64_t(width)*height*count*bpp);
    for(size_t i=0;i<w.data.size();++i) w.data[i]=uint8_t(seed*37u+level*19u+layer*11u+i*17u+(i>>4));
    return w;
}
static std::vector<std::vector<uint8_t>> initial_pixels(const GpuImage& img) {
    std::vector<std::vector<uint8_t>> out;
    const uint32_t bpp=img.format==0x29?8:4;
    for(uint32_t mip=0;mip<img.levels;++mip)for(uint32_t layer=0;layer<img.layers;++layer)
        out.emplace_back(uint64_t(std::max(1u,img.width>>mip))*std::max(1u,img.height>>mip)*bpp,0xA5);
    return out;
}
// Independent sequential reference: no production validation, planner, dedup,
// packing, or generated Vulkan regions are used to obtain these expected bytes.
static void reference_write(std::vector<std::vector<uint8_t>>& out,const GpuImage& img,const Texture::TexelWrite& w) {
    if(w.level>=img.levels)return;
    const uint32_t width=std::max(1u,img.width>>w.level),height=std::max(1u,img.height>>w.level);
    const uint32_t bpp=img.format==0x29?8:4;
    if(!w.w||!w.h||!w.d||uint64_t(w.x)+w.w>width||uint64_t(w.y)+w.h>height||uint64_t(w.z)+w.d>img.layers||
       w.data.size()!=uint64_t(w.w)*w.h*w.d*bpp)return;
    for(uint32_t layer=0;layer<w.d;++layer)for(uint32_t row=0;row<w.h;++row) {
        auto& dest=out.at(w.level*img.layers+w.z+layer);
        const uint64_t at=(uint64_t(w.y+row)*width+w.x)*bpp;
        const uint64_t from=(uint64_t(layer)*w.h+row)*w.w*bpp;
        std::copy_n(w.data.data()+from,w.w*bpp,dest.data()+at);
    }
}
static void run_case(const char* label,Texture& t,GpuImage& img,bool panvk,bool grouped,bool unchanged=false) {
    panvk_enabled=panvk;destination=&img;allocation_count=copy_calls=copy_regions=barriers=upload_bytes=0;buffers.clear();
    unordered_writes.clear();check_order=panvk&&((t.target==9&&t.width==16&&t.height==16)||(t.target==4&&t.width==512&&t.height==512&&t.depth==16));
    pixels=initial_pixels(img);auto expected=pixels;
    for(const auto& w:t.writes)reference_write(expected,img,w);
    const auto input_count=t.writes.size();const auto saved_layout=img.layout;
    t.has_writes.store(!t.writes.empty());apply_texel_writes(1,t,img);
    require(pixels==expected,std::string(label)+": final texture differs from chronological CPU reference");
    require(t.writes.empty()&&!t.has_writes.load(),std::string(label)+": queue was not drained");
    require(img.layout==saved_layout,std::string(label)+": image layout was not restored");
    if(grouped) {
        require(copy_calls==1,std::string(label)+": driver still receives one copy call per write");
        require(allocation_count==1,std::string(label)+": upload data was not packed into one allocation");
    }
    if(unchanged)require(copy_calls==input_count&&allocation_count==input_count,std::string(label)+": unrelated path changed");
    const auto count=copy_calls;apply_texel_writes(1,t,img);
    require(copy_calls==count,std::string(label)+": drained writes were repeated");
    std::printf("PASS %s: %zu input writes, %llu copy calls, %llu regions, %llu upload allocations\n",label,input_count,
                (unsigned long long)copy_calls,(unsigned long long)copy_regions,(unsigned long long)allocation_count);
}
static void array_texture(Texture& t,GpuImage& img,uint32_t format) {
    t.width=t.height=512;t.depth=16;t.levels=1;t.target=4;t.format=format;
    img.width=img.height=512;img.layers=16;img.levels=1;img.format=format;
    img.view_type=VK_IMAGE_VIEW_TYPE_2D_ARRAY;
}
static void array_tests() {
    for(const uint32_t format:{0x25u,0x29u}) {
        const uint32_t bpp=format==0x29?8:4;
        const std::string suffix=format==0x29?" RGBA16F":" RGBA8";
        {
            Texture t;GpuImage img;array_texture(t,img,format);panvk_enabled=true;
            ViewInfo view;view.layers=1;
            std::array<uint32_t,6> region{32,48,0,32,16,1};
            CPU cpu;cpu.x[0]=reinterpret_cast<uint64_t>(&t);cpu.x[1]=reinterpret_cast<uint64_t>(&view);
            cpu.x[2]=reinterpret_cast<uint64_t>(region.data());
            for(uint32_t i=0;i<3;++i) {
                view.min_layer=i==1?9:3;
                auto bytes=make_write(0,view.min_layer,32,16,7+i,bpp,32,48).data;
                cpu.x[3]=reinterpret_cast<uint64_t>(bytes.data());
                write_texels(cpu,0,0);
            }
            require(t.writes.size()==3&&t.writes[0].z==3&&t.writes[1].z==9&&t.writes[2].z==3,
                    "array enqueue dropped different texture-view base layers");
            run_case(("array views keep distinct destinations"+suffix).c_str(),t,img,true,false);
            require(copy_regions==2,"array dedup merged distinct view layers or kept an exact overwrite");
            auto bytes=make_write(0,0,32,16,31,bpp,32,48).data;
            cpu.x[3]=reinterpret_cast<uint64_t>(bytes.data());
            region[2]=1;write_texels(cpu,0,0);require(t.writes.empty(),"array enqueue accepted relative layer outside view");
            region[2]=0;view.min_layer=16;write_texels(cpu,0,0);
            require(t.writes.empty(),"array enqueue accepted layer outside image");
            view.min_layer=UINT32_MAX;region[2]=1;view.layers=2;write_texels(cpu,0,0);
            require(t.writes.empty(),"array enqueue accepted absolute-layer overflow");
            view.min_layer=3;view.layers=1;region[2]=0;view.base_level=1;write_texels(cpu,0,0);
            require(t.writes.empty(),"array enqueue accepted mip outside image");
            view.base_level=0;panvk_enabled=false;write_texels(cpu,0,0);
            require(t.writes.size()==1&&t.writes[0].z==0&&t.writes[0].data==bytes,
                    "array enqueue changed stock-driver view handling");
            std::printf("PASS array enqueue invalid ranges and stock-driver exclusion%s\n",suffix.c_str());
        }
        {
            Texture t;GpuImage img;array_texture(t,img,format);panvk_enabled=true;
            t.levels=0;t.samples=0; // NVN defaults canonicalize to one mip/sample.
            ViewInfo view;view.min_layer=7;view.layers=1;
            std::array<uint32_t,6> region{240,272,0,32,16,1};
            CPU cpu;cpu.x[0]=reinterpret_cast<uint64_t>(&t);cpu.x[1]=reinterpret_cast<uint64_t>(&view);
            cpu.x[2]=reinterpret_cast<uint64_t>(region.data());
            std::vector<uint8_t> bytes;
            for(uint32_t i=0;i<2;++i) {
                bytes=make_write(0,7,32,16,41+i,bpp,240,272).data;
                cpu.x[3]=reinterpret_cast<uint64_t>(bytes.data());
                write_texels(cpu,0,0);
            }
            require(t.writes.size()==2&&t.writes[0].z==7&&t.writes[1].z==7&&
                    t.writes[0].level==0&&t.writes[1].level==0,
                    "array raw zero mip/sample defaults bypassed view resolution or rejected mip zero");
            run_case(("array zero mip/sample defaults canonicalized"+suffix).c_str(),t,img,true,false);
            require(copy_regions==1&&upload_bytes==uint64_t(32)*16*bpp,
                    "array raw zero mip/sample defaults bypassed replay deduplication");
            view.base_level=1;write_texels(cpu,0,0);
            require(t.writes.empty(),"array raw zero mip count incorrectly permits mip one");
        }
        {
            Texture t;GpuImage img;array_texture(t,img,format);
            const uint64_t input_count=21805,rect_bytes=uint64_t(32)*16*bpp;
            t.writes.reserve(input_count);
            for(uint32_t i=0;i<input_count;++i) {
                const uint32_t slot=i%256,layer=slot/16,rect=slot%16;
                t.writes.push_back(make_write(0,layer,32,16,i/256,bpp,
                                              16+(rect%4)*64,20+(rect/4)*64));
            }
            run_case(("21805 repeated array rectangles"+suffix).c_str(),t,img,true,false);
            require(copy_regions==256,"array batch did not retain exactly the final 256 destinations");
            require(upload_bytes==256*rect_bytes,"array upload still contains overwritten rectangle data");
            std::printf("PASS array upload reduction%s: %llu -> %llu bytes\n",suffix.c_str(),
                        (unsigned long long)(input_count*rect_bytes),(unsigned long long)upload_bytes);
        }
        {
            Texture t;GpuImage img;array_texture(t,img,format);
            t.writes.push_back(make_write(0,4,32,32,1,bpp,96,128));
            t.writes.push_back(make_write(0,4,24,20,2,bpp,112,140));
            t.writes.push_back(make_write(0,4,32,32,3,bpp,96,128));
            t.writes.push_back(make_write(0,4,8,12,4,bpp,100,132));
            t.writes.push_back(make_write(0,5,32,32,5,bpp,96,128));
            t.writes.push_back(make_write(0,8,16,16,6,bpp,200,250,2));
            t.writes.push_back(make_write(0,9,8,8,7,bpp,204,254));
            run_case(("array partial and multilayer overlaps"+suffix).c_str(),t,img,true,false);
            require(barriers>=3,"array partial/multilayer overlaps lacked transfer dependencies");
        }
        {
            Texture t;GpuImage img;array_texture(t,img,format);panvk_enabled=true;
            ViewInfo view;view.min_layer=8;view.layers=4;
            std::array<uint32_t,6> region{450,460,1,32,16,2};
            const uint64_t row_bytes=32*bpp,row_stride=row_bytes+24,image_stride=row_stride*16+40;
            auto bytes=make_write(0,9,32,16,19,bpp,450,460,2).data;
            std::vector<uint8_t> strided(image_stride*2,0xFE);
            for(unsigned layer=0;layer<2;++layer)for(unsigned row=0;row<16;++row)
                std::memcpy(strided.data()+layer*image_stride+row*row_stride,
                            bytes.data()+(layer*16+row)*row_bytes,row_bytes);
            CPU cpu;cpu.x[0]=reinterpret_cast<uint64_t>(&t);cpu.x[1]=reinterpret_cast<uint64_t>(&view);
            cpu.x[2]=reinterpret_cast<uint64_t>(region.data());cpu.x[3]=reinterpret_cast<uint64_t>(strided.data());
            write_texels(cpu,row_stride,image_stride);
            require(t.writes.size()==1&&t.writes[0].z==9&&t.writes[0].d==2&&t.writes[0].data==bytes,
                    "strided array enqueue lost layer data or included row/image padding");
            run_case(("strided multilayer array enqueue"+suffix).c_str(),t,img,true,false);
        }
        {
            Texture t;GpuImage img;array_texture(t,img,format);
            t.writes.push_back(make_write(0,15,32,16,1,bpp,480,496));
            t.writes.push_back(make_write(0,15,33,16,2,bpp,480,496));
            t.writes.push_back(make_write(0,16,32,16,3,bpp,480,496));
            t.writes.push_back(make_write(0,15,32,16,4,bpp,480,496,2));
            t.writes.push_back(make_write(1,15,32,16,5,bpp,16,16));
            t.writes.push_back(make_write(0,15,32,16,6,bpp,480,496));t.writes.back().data.pop_back();
            t.writes.push_back(make_write(0,15,0,16,7,bpp,480,496));
            t.writes.push_back(make_write(0,15,32,16,8,bpp,UINT32_MAX,496));
            run_case(("array invalid ranges and payload"+suffix).c_str(),t,img,true,false);
            require(copy_regions==1,"array invalid input reached the driver or replaced the valid earlier write");
        }
        {
            Texture t;GpuImage img;array_texture(t,img,format);
            img.layout=VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL;
            t.writes.push_back(make_write(0,7,64,32,4,bpp,100,100));
            run_case(("array first drained batch"+suffix).c_str(),t,img,true,false);
            auto expected=pixels;
            t.writes.push_back(make_write(0,7,32,16,5,bpp,120,104));
            t.writes.push_back(make_write(0,7,32,16,6,bpp,120,104));
            t.writes.push_back(make_write(0,12,16,16,7,bpp,16,16));
            for(const auto& w:t.writes)reference_write(expected,img,w);
            const auto before=copy_regions,prior_barriers=barriers;
            t.has_writes.store(true);apply_texel_writes(1,t,img);
            require(pixels==expected,"second array batch lost previous contents or violated last-writer semantics");
            require(copy_regions==before+2&&barriers>prior_barriers,"second array batch lacks bounded copies/dependency");
            const auto done=copy_regions;apply_texel_writes(1,t,img);
            require(copy_regions==done&&t.writes.empty()&&!t.has_writes.load(),"array writes repeated after drain");
            std::printf("PASS array consecutive batches preserve untouched data%s\n",suffix.c_str());
        }
        {
            Texture t;GpuImage img;array_texture(t,img,format);
            for(unsigned i=0;i<6;++i)t.writes.push_back(make_write(0,6,32,16,i,bpp,32,48));
            run_case(("stock-driver array path unchanged"+suffix).c_str(),t,img,false,false,true);
        }
    }
}

static int test_main() {
    array_tests();
    {
        Texture t;GpuImage img;panvk_enabled=true;
        ViewInfo view;view.min_layer=120;view.layers=6;view.base_level=1;
        std::array<uint32_t,6> region{0,0,4,8,8,1};
        auto bytes=make_write(1,124,8,8,3).data;
        CPU cpu;cpu.x[0]=reinterpret_cast<uint64_t>(&t);cpu.x[1]=reinterpret_cast<uint64_t>(&view);
        cpu.x[2]=reinterpret_cast<uint64_t>(region.data());cpu.x[3]=reinterpret_cast<uint64_t>(bytes.data());
        write_texels(cpu,0,0);
        require(t.writes.size()==1&&t.writes[0].z==124&&t.writes[0].level==1&&t.writes[0].data==bytes,
                "enqueue did not resolve cube view's relative layer and preserve bytes");
        run_case("production enqueue and replay preserve view layer",t,img,true,true);
        region[2]=6;write_texels(cpu,0,0);require(t.writes.empty(),"enqueue accepted layer outside six-face view");
        view.min_layer=383;view.layers=6;region[2]=1;write_texels(cpu,0,0);
        require(t.writes.empty(),"enqueue accepted layer outside actual image");
        view.min_layer=UINT32_MAX;region[2]=1;write_texels(cpu,0,0);
        require(t.writes.empty(),"enqueue accepted overflowing absolute layer");
        view.min_layer=120;view.layers=6;region[2]=4;panvk_enabled=false;
        write_texels(cpu,0,0);
        require(t.writes.size()==1&&t.writes[0].z==4&&t.writes[0].data==bytes,
                "non-PanVK enqueue behavior changed");
        std::puts("PASS enqueue rejects invalid view/image ranges and preserves stock driver behavior");
    }
    {
        Texture t;panvk_enabled=true;ViewInfo view;view.min_layer=18;view.layers=6;
        std::array<uint32_t,6> region{0,0,2,16,16,2};
        const uint64_t row_stride=144,image_stride=row_stride*16+32;
        auto bytes=make_write(0,20,16,16,11,8,0,0,2).data;
        std::vector<uint8_t> strided(image_stride*2,0xFE);
        for(unsigned layer=0;layer<2;++layer)for(unsigned row=0;row<16;++row)
            std::memcpy(strided.data()+layer*image_stride+row*row_stride,bytes.data()+(layer*16+row)*128,128);
        CPU cpu;cpu.x[0]=reinterpret_cast<uint64_t>(&t);cpu.x[1]=reinterpret_cast<uint64_t>(&view);
        cpu.x[2]=reinterpret_cast<uint64_t>(region.data());cpu.x[3]=reinterpret_cast<uint64_t>(strided.data());
        write_texels(cpu,row_stride,image_stride);
        require(t.writes.size()==1&&t.writes[0].z==20&&t.writes[0].d==2&&t.writes[0].data==bytes,
                "strided enqueue copied padding or lost a face");
        GpuImage img;run_case("strided multilayer enqueue",t,img,true,false);
    }
    {
        Texture t;GpuImage img;std::mt19937 random(0x27);
        std::vector<unsigned> destinations(384*5);std::iota(destinations.begin(),destinations.end(),0);
        for(unsigned round=0;round<40;++round) {
            std::shuffle(destinations.begin(),destinations.end(),random);
            for(unsigned sub:destinations) { const auto mip=sub/384,layer=sub%384,n=16u>>mip;
                t.writes.push_back(make_write(mip,layer,n,n,round)); }
        }
        run_case("76800 repeated cube writes",t,img,true,true);
        require(copy_regions==5,"complete cube did not form one contiguous region per mip");
    }
    {
        Texture t;GpuImage img;
        for(unsigned round=0;round<4;++round)for(unsigned mip=0;mip<5;++mip)for(unsigned layer=0;layer<384;++layer)
            if((layer+3*mip)%11<5){ const auto n=16u>>mip;t.writes.push_back(make_write(mip,layer,n,n,round+4)); }
        run_case("sparse layers and mip holes",t,img,true,true);
        require(copy_regions>5,"holes were accidentally filled or ignored");
    }
    {
        Texture t;GpuImage img;
        t.writes.push_back(make_write(0,17,16,16,1));
        t.writes.push_back(make_write(0,17,8,8,2,8,4,4));
        t.writes.push_back(make_write(0,17,16,16,3));
        t.writes.push_back(make_write(0,17,4,4,4,8,2,1));
        t.writes.push_back(make_write(1,18,8,8,5));
        t.writes.push_back(make_write(0,23,16,16,6,8,0,0,2));
        run_case("partial overlaps preserve chronological writes",t,img,true,false);
        require(barriers>=2,"overlapping copies lacked transfer-write dependencies");
    }
    {
        Texture t;GpuImage img;
        for(unsigned i=0;i<12;++i)t.writes.push_back(make_write(i%5,383-i%2,16u>>(i%5),16u>>(i%5),i));
        run_case("stock driver cube path",t,img,false,false,true);
    }
    {
        Texture t;GpuImage img;t.width=t.height=512;t.depth=t.levels=1;t.target=1;t.format=0x25;
        img.width=img.height=512;img.layers=img.levels=1;img.view_type=VK_IMAGE_VIEW_TYPE_2D;img.format=0x25;
        for(unsigned i=0;i<8;++i)t.writes.push_back(make_write(0,0,64,64,i,4,16,32));
        run_case("font atlas path remains unchanged",t,img,true,false,true);
    }
    {
        Texture t;GpuImage img;t.writes.push_back(make_write(0,383,16,16,7));
        t.writes.push_back(make_write(0,384,16,16,8));
        t.writes.push_back(make_write(0,383,16,16,9,8,0,0,2));
        t.writes.push_back(make_write(5,0,1,1,10));
        run_case("out of range subresources rejected",t,img,true,false);
    }
    {
        Texture t;GpuImage img;img.layout=VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL;
        t.writes.push_back(make_write(0,22,16,16,1));
        run_case("already-transfer-destination image",t,img,true,true);
        require(barriers>=1,"consecutive drained batches lacked transfer-write dependency");
    }
    {
        Texture t;GpuImage img;run_case("empty queue",t,img,true,false,true);
        require(!img.texels&&copy_calls==0,"empty queue mutated image ownership");
    }
    return 0;
}
} // namespace nx::nvn
int main(){try{return nx::nvn::test_main();}catch(const std::exception& e){std::fprintf(stderr,"FAIL: %s\n",e.what());return 1;}}
'''


def run(source_root):
    nvn = source_root / "runtime/src/nvn"
    source = (nvn / "nvn_pipeline.cpp").read_text()
    objects_source=(nvn/"nvn_objects.cpp").read_text()
    start = source.index("// Pending nvnTextureWriteTexels regions")
    stop = source.index("uint64_t g_submit_serial", start)
    helpers = [name for name in (
        "nvn_panvk.h", "nvn_texel_batch.h", "nvn_texel_ranges.h", "nvn_texel_layers.h",
        "nvn_texel_geometry.h", "nvn_cube_copy_plan.h", "nvn_nier_lighting_cube.h",
        "nvn_nier_texel_target.h", "nvn_nier_texel_targets.h", "nvn_nier_lighting_textures.h"
    ) if (nvn / name).exists() and ('"'+name+'"') in source+objects_source]
    prefix = PREFIX.replace("__HELPER_INCLUDES__", "\n".join(f'#include "{name}"' for name in helpers))
    compiler = shutil.which("c++") or shutil.which("g++") or shutil.which("clang++")
    if not compiler:
        raise RuntimeError("A host C++17 compiler is required")
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("NX_NIER_PANVK_"):
            env.pop(key)
    with tempfile.TemporaryDirectory(prefix="panvk-texel-transfer-") as temp:
        cpp=Path(temp)/"fixture.cpp";binary=Path(temp)/"fixture"
        enqueue_start=objects_source.index("void write_texels(CPU& c,")
        enqueue_stop=objects_source.index("void TextureWriteTexels(CPU& c)",enqueue_start)
        cpp.write_text(prefix+objects_source[enqueue_start:enqueue_stop]+source[start:stop]+SUFFIX)
        result=subprocess.run([compiler,"-std=c++17","-O2","-Wall","-Wextra","-Wno-unused-function","-I",str(nvn),str(cpp),"-o",str(binary)],text=True,capture_output=True)
        if result.returncode:
            raise RuntimeError(result.stderr)
        subprocess.run([str(binary)],env=env,check=True)


if __name__ == "__main__":
    parser=argparse.ArgumentParser()
    root=Path(__file__).resolve().parents[1]
    parser.add_argument("--source-root",type=Path,default=root)
    args=parser.parse_args()
    run(args.source_root.resolve())
