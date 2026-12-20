# ওপেন-সোর্স ইমেজ জেনারেশন স্কিল (GitHub Top 5 & Vision Matching)

তাকওয়া মশলা বাজারের ছবিগুলো যাতে কখনো গম (`wheat`), মেথি (`fenugreek`) বা ভুল খাবারের ছবি তৈরি না করে, তার জন্য GitHub-এর সেরা ৫টি ওপেন-সোর্স ইমেজ জেনারেশন প্রজেক্ট বিশ্লেষণ করে অটোমেশনে যুক্ত করা হয়েছে:

1. **`black-forest-labs/flux` (~26.1k GitHub Stars)** — *সার্ভারলেস ও প্রধান এআই ইঞ্জিন*
   - Diffusion Transformer (`FLUX.1 [schnell]` / `[dev]`) আর্কিটেকচার; Cloudflare Workers AI-এ ফ্রি সার্ভারে চলার উপযোগী ও কোনো ওয়াটারমার্ক দেয় না।
   - উদ্ভিদগত স্পষ্ট ডিসঅ্যাম্বিগুয়েশন প্রম্পটসহ তাকওয়ার মূল ইমেজ জেনারেটর হিসেবে ব্যবহৃত হচ্ছে।

2. **`AUTOMATIC1111/stable-diffusion-webui` (~165k GitHub Stars)** — *১ নম্বর ওপেন-সোর্স WebUI ইঞ্জিন*
   - `/sdapi/v1/txt2img` REST API ও `negative_prompt` (যেমন `no wheat, no barley, no fenugreek`) সাপোর্ট সহ `OpenSourceWebUIImageClient` হিসেবে ইন্টিগ্রেট করা হয়েছে (`OPENSOURCE_IMAGE_WEBUI_URL` দিলে সরাসরি চালু হবে)।

3. **`Comfy-Org/ComfyUI` (~152k GitHub Stars)** — *নোড-ভিত্তিক ডিফিউশন ওয়ার্কফ্লো ইঞ্জিন*
   - FLUX/SDXL/ControlNet কাস্টম ওয়ার্কফ্লো চালানোর জন্য `/prompt` ও কাস্টম ইমেজ পাইপলাইনের সাথে সামঞ্জস্যপূর্ণ রাখা হয়েছে।

4. **`huggingface/diffusers` (~35.1k GitHub Stars)** — *পাইথন ডিফিউশন ও Hugging Face Inference পাইপলাইন*
   - `HuggingFaceDiffusersClient`-এর মাধ্যমে `black-forest-labs/FLUX.1-dev` বা `Tongyi-MAI/Z-Image-Turbo`-এর মতো ওপেন-ওয়েট মডেল চালাতে `HUGGINGFACE_API_TOKEN` দিয়ে সরাসরি সাপোর্ট যুক্ত করা হয়েছে।

5. **`pollinations/pollinations`** — *ওপেন-সোর্স মাল্টি-মডেল API ও ভিজ্যুয়াল গেটওয়ে*
   - `PollinationsImageClient` হিসেবে যুক্ত করা হয়েছে (তবে বিনা টোকেনে ডানদিকে ছোট ওয়াটারমার্ক আসায় `POLLINATIONS_ENABLED=false` রাখা হয়েছে এবং চাইলে চালু করা যায়)।

### ভিশন ক্রিটিক ও বাস্তব ছবির সুরক্ষা স্তর
- প্রতিটি তৈরি হওয়া ছবি পোস্ট করার আগে **Gemini Vision (`ImageVisionVerifier`)** দিয়ে পরীক্ষা করা হয়—ছবিতে গম/মেথি/ভুল খাবার বা টেক্সট ত্রুটি থাকলে ছবিটি বাতিল করা হয়, এবং **Wikimedia Commons Open-Source Photography API** অথবা যাচাইকৃত **কাস্টম ফটো লাইব্রেরি (`media/library/`)** থেকে সঠিক ছবি বেছে লোগো বসানো হয়।
- সবশেষে চূড়ান্ত ছবির ভেতর আসলে যা আছে তার বিবরণ নিয়েই ক্যাপশন লেখা হয়।
