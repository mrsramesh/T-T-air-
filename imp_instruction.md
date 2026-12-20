1. kya sysytem me proxcy hai 
2.kya system detection proof hai 
3.how to handle when change in website . tab kese track karega awb ko. 
4. how to avoid blocking the scrapper 
5.NOTE JAB  AAPKO PATA THA PROXY ES BEST TO AAPNI KYO SYSTEM ME ADD NAHI KIYA . KYA AAP NAHI CHAHTE HO KE SYSTEM BEST SE BEST BANE . 



235-36000274
235-3592-8513
 235-3592-8502


button ko decable karo taaki pta lagi ke kaam background me chal rha hai 
Fix Memory Leaks and Concurrency Capping es se problem ?

==========================
point 1: thread id kese find karogi . 
point 2 : same thread me msg kese send karogi. 
point 3 : add more airlines 
points4 : introduce ai for generating promtps .
point 5 : 020-05145663 ,020-05145663 es number ko lh "The AWB has not been found or requires login" ye show kar rha hai but jab email check kiya hai to proper emilas aaya hai depart ka. 
point 6 : 235-53399835  'shipment is not found by given awb number' ye number exist nahi karta hai .  email nahi mila 
point 7 : 'No tracking information found for 077-59068973' 
point 8: muji lag rha hai ke delay pe kaam karna hoga and system abhi bhi delay me od data show kar rha hai ese dekho . 
point 9 : 

921,319 nahi . 

==========================
point 10 (074 KLM / AFKL Cargo - WIP Note):
- 232 (MASkargo) is 100% production ready and tested.
- 074 (KLM / AFKL Cargo) is integrated in backend & UI (afkl_tracker/), but live scraping on https://www.afklcargo.com/mycargo/shipment/detail/074-XXXXXXXX is currently blocked by Akamai Bot Manager (resets HTTP/2 with net::ERR_HTTP2_PROTOCOL_ERROR on chunk-*.js / hangs /mycargo/api/tnt-api/shipments/... on Loading...).
- Both Method 1 (direct detail URL) and Method 2 (track-trace.com -> Track direct -> afklcargo.com) hit the same Akamai block in automated Chrome (headless and headed).
- Next steps when continuing:
  1. Register free API key at https://developer.airfranceklm.com/ and add AFKL_API_KEY to .env for <1s official API tracking (074 & 057), OR
  2. Rely on Email Intelligence (bulk_tracker/email_intelligence.py) + add UNREACHABLE 1-click portal card in UI (like Turkish 235).

  
