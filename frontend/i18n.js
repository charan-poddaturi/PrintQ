/* Telugu and Hindi for the customer page. English is the source text; each entry is [Telugu, Hindi]. */
(function () {
  const WORDS = {
    'Quick Print Order': ['త్వరిత ప్రింట్ ఆర్డర్', 'झटपट प्रिंट ऑर्डर'],
    'New Order': ['కొత్త ఆర్డర్', 'नया ऑर्डर'],
    'My Orders': ['నా ఆర్డర్లు', 'मेरे ऑर्डर'],

    'Drop files to print': ['ప్రింట్ చేయాల్సిన ఫైళ్లు ఇక్కడ ఇవ్వండి', 'प्रिंट करने वाली फ़ाइलें यहाँ डालें'],
    'or tap to browse from phone': ['లేదా ఫోన్ నుండి ఎంచుకోవడానికి నొక్కండి', 'या फ़ोन से चुनने के लिए टैप करें'],
    'Accepted: PDF, DOC/DOCX, PPT/PPTX, XLS/XLSX, TXT, Images, ZIP': ['ఇవి పంపవచ్చు: PDF, DOC/DOCX, PPT/PPTX, XLS/XLSX, TXT, ఫోటోలు, ZIP', 'ये भेज सकते हैं: PDF, DOC/DOCX, PPT/PPTX, XLS/XLSX, TXT, फ़ोटो, ZIP'],
    'PDF, Word, PowerPoint, photos': ['PDF, Word, PowerPoint, ఫోటోలు', 'PDF, Word, PowerPoint, फ़ोटो'],
    '🪪 ID card: front + back on one page': ['🪪 ID కార్డ్: ముందు + వెనుక ఒకే పేజీలో', '🪪 ID कार्ड: आगे + पीछे एक ही पेज पर'],
    'Max': ['గరిష్టం', 'अधिकतम'],
    '/file': ['/ఫైల్', '/फ़ाइल'],
    '/order': ['/ఆర్డర్', '/ऑर्डर'],
    'Up to': ['గరిష్టంగా', 'अधिकतम'],
    'files': ['ఫైళ్లు', 'फ़ाइलें'],
    'Auto-deleted in 24h': ['24 గంటల్లో తొలగిపోతాయి', '24 घंटे में अपने-आप हट जाती हैं'],
    'Continue →': ['కొనసాగండి →', 'आगे बढ़ें →'],
    '+ Add': ['+ చేర్చండి', '+ जोड़ें'],
    'This print shop is currently closed and not accepting new orders.': ['ఈ ప్రింట్ షాప్ ప్రస్తుతం మూసి ఉంది. కొత్త ఆర్డర్లు తీసుకోవడం లేదు.', 'यह प्रिंट दुकान अभी बंद है। नए ऑर्डर नहीं लिए जा रहे।'],

    'Ready': ['సిద్ధం', 'तैयार'],
    '✓ Ready': ['✓ సిద్ధం', '✓ तैयार'],
    '⏳ Converting & counting pages…': ['⏳ పేజీలు లెక్కిస్తోంది…', '⏳ पेज गिने जा रहे हैं…'],
    '↻ Retry': ['↻ మళ్లీ ప్రయత్నించండి', '↻ फिर कोशिश करें'],
    'Remove': ['తీసివేయండి', 'हटाएँ'],
    'Preparing…': ['సిద్ధం చేస్తోంది…', 'तैयार किया जा रहा है…'],
    'Upload failed — check signal': ['అప్‌లోడ్ కాలేదు — సిగ్నల్ చూడండి', 'अपलोड नहीं हुआ — सिग्नल देखें'],
    'Upload paused — tap Retry to continue': ['అప్‌లోడ్ ఆగింది — మళ్లీ ప్రయత్నించండి నొక్కండి', 'अपलोड रुक गया — फिर कोशिश करें दबाएँ'],
    'Connection lost — tap Retry to resume where it stopped': ['కనెక్షన్ పోయింది — ఆగిన చోటు నుండి కొనసాగించడానికి మళ్లీ ప్రయత్నించండి నొక్కండి', 'कनेक्शन टूट गया — वहीं से जारी करने के लिए फिर कोशिश करें दबाएँ'],
    'Could not read this file. Pick it again from your phone storage.': ['ఈ ఫైల్ చదవలేకపోయాం. ఫోన్ నుండి మళ్లీ ఎంచుకోండి.', 'यह फ़ाइल पढ़ी नहीं जा सकी। फ़ोन से दोबारा चुनें।'],
    'Invalid server response': ['సర్వర్ నుండి తప్పు సమాధానం', 'सर्वर से गलत जवाब मिला'],
    'Could not reach the shop. Check the Wi-Fi, then tap Retry.': ['షాప్‌కు కనెక్ట్ కాలేదు. ఇంటర్నెట్ చూసి, మళ్లీ ప్రయత్నించండి.', 'दुकान से कनेक्ट नहीं हुआ। इंटरनेट देखें, फिर कोशिश करें।'],
    'Conversion failed': ['ఫైల్ మార్చడం కుదరలేదు', 'फ़ाइल बदली नहीं जा सकी'],
    'File preparation timed out. Please remove and upload again.': ['ఎక్కువ సమయం పట్టింది. ఫైల్ తీసివేసి మళ్లీ అప్‌లోడ్ చేయండి.', 'बहुत समय लग गया। फ़ाइल हटाकर दोबारा अपलोड करें।'],
    'Could not start upload': ['అప్‌లోడ్ మొదలుకాలేదు', 'अपलोड शुरू नहीं हुआ'],
    'Could not finish upload': ['అప్‌లోడ్ పూర్తికాలేదు', 'अपलोड पूरा नहीं हुआ'],

    '← Back': ['← వెనుకకు', '← पीछे'],
    'Print Options': ['ప్రింట్ ఆప్షన్లు', 'प्रिंट विकल्प'],
    'Estimated Total': ['అంచనా మొత్తం', 'अनुमानित कुल'],
    'Updating price…': ['ధర లెక్కిస్తోంది…', 'दाम जोड़ा जा रहा है…'],
    'Calculating…': ['లెక్కిస్తోంది…', 'हिसाब हो रहा है…'],
    'Your Details': ['మీ వివరాలు', 'आपकी जानकारी'],
    'Name *': ['పేరు *', 'नाम *'],
    'Your name': ['మీ పేరు', 'आपका नाम'],
    'Mobile Number *': ['మొబైల్ నంబర్ *', 'मोबाइल नंबर *'],
    '10-digit mobile number': ['10 అంకెల మొబైల్ నంబర్', '10 अंकों का मोबाइल नंबर'],
    'Used only to verify your order at pickup.': ['ప్రింట్ తీసుకునేటప్పుడు మీ ఆర్డర్ సరిచూడటానికి మాత్రమే.', 'सिर्फ़ प्रिंट देते समय आपका ऑर्डर जाँचने के लिए।'],
    'Notes (optional)': ['గమనిక (అవసరమైతే)', 'नोट (वैकल्पिक)'],
    'Binding or paper notes…': ['బైండింగ్ లేదా పేపర్ గురించి…', 'बाइंडिंग या पेपर के बारे में…'],
    'Place Order': ['ఆర్డర్ ఇవ్వండి', 'ऑर्डर करें'],
    'Pay at the counter or via shop UPI on pickup.': ['ప్రింట్ తీసుకునేటప్పుడు కౌంటర్‌లో లేదా షాప్ UPI ద్వారా చెల్లించండి.', 'प्रिंट लेते समय काउंटर पर या दुकान के UPI से भुगतान करें।'],
    'Paper Size': ['పేపర్ సైజు', 'पेपर साइज़'],
    'Paper Type': ['పేపర్ రకం', 'पेपर का प्रकार'],
    'Colour': ['కలర్', 'कलर'],
    'B&W': ['బ్లాక్ & వైట్', 'ब्लैक & व्हाइट'],
    'Sides': ['వైపులు', 'साइड'],
    'Single': ['ఒక వైపు', 'एक तरफ़'],
    'Double': ['రెండు వైపులా', 'दोनों तरफ़'],
    'Copies': ['కాపీలు', 'कॉपी'],
    'Pages per sheet': ['ఒక షీట్‌కు పేజీలు', 'एक शीट पर पेज'],
    'Page range (optional)': ['ఏ పేజీలు (అవసరమైతే)', 'कौन-से पेज (वैकल्पिक)'],
    'All (or e.g. 1-5,8)': ['అన్నీ (లేదా 1-5,8)', 'सभी (या 1-5,8)'],
    'Binding': ['బైండింగ్', 'बाइंडिंग'],
    'Detected Page Count': ['పేజీల సంఖ్య', 'पेजों की संख्या'],
    'None': ['వద్దు', 'नहीं'],
    'Spiral': ['స్పైరల్', 'स्पाइरल'],
    'Stapling': ['స్టేప్లింగ్', 'स्टेपल'],
    'Comb': ['కోంబ్', 'कोम्ब'],
    'Wiro': ['వైరో', 'वायरो'],
    'Preview': ['ప్రివ్యూ', 'झलक'],
    'Subtotal': ['ఉప మొత్తం', 'उप-योग'],
    'Total': ['మొత్తం', 'कुल'],
    'Pick up at the shop': ['షాప్‌లో తీసుకుంటాను', 'दुकान से ले लूँगा'],
    'Deliver to me': ['నాకు డెలివరీ చేయండి', 'मुझे डिलीवर करें'],
    'How do you want your prints?': ['మీ ప్రింట్లు ఎలా కావాలి?', 'आपके प्रिंट कैसे चाहिए?'],
    'Where should we deliver?': ['ఎక్కడికి డెలివరీ చేయాలి?', 'कहाँ डिलीवर करें?'],
    'Choose a place': ['ప్రదేశం ఎంచుకోండి', 'जगह चुनें'],
    'Room, block or landmark': ['గది, బ్లాక్ లేదా గుర్తు', 'कमरा, ब्लॉक या पहचान की जगह'],
    'e.g. Block C, room 214': ['ఉదా: బ్లాక్ C, గది 214', 'जैसे: ब्लॉक C, कमरा 214'],
    'Delivery fee': ['డెలివరీ ఛార్జీ', 'डिलीवरी शुल्क'],
    'Print total': ['ప్రింట్ మొత్తం', 'प्रिंट की रकम'],
    'Total to pay': ['చెల్లించాల్సిన మొత్తం', 'कुल देय राशि'],
    'Delivery to': ['డెలివరీ చిరునామా:', 'डिलीवरी का पता:'],
    '🛵 Delivery': ['🛵 డెలివరీ', '🛵 डिलीवरी'],
    'Waiting for your payment': ['మీ చెల్లింపు కోసం ఎదురుచూస్తున్నాం', 'आपके भुगतान का इंतज़ार है'],
    'Pay first. Your print starts as soon as the shop sees your payment.': ['ముందు చెల్లించండి. షాప్‌కు చెల్లింపు కనిపించగానే మీ ప్రింట్ మొదలవుతుంది.', 'पहले भुगतान करें। दुकान को भुगतान दिखते ही आपका प्रिंट शुरू हो जाएगा।'],
    'Ready for delivery': ['డెలివరీకి సిద్ధం', 'डिलीवरी के लिए तैयार'],
    'We will bring it to you soon.': ['త్వరలో మీ దగ్గరకు తీసుకొస్తాం.', 'जल्द ही आपके पास पहुँचाएँगे।'],
    'Keep this token. We will bring your prints to you.': ['ఈ టోకెన్ దాచుకోండి. మీ ప్రింట్లు మీ దగ్గరకు తీసుకొస్తాం.', 'यह टोकन संभालकर रखें। हम आपके प्रिंट आपके पास पहुँचाएँगे।'],
    'Delivered': ['డెలివరీ అయింది', 'डिलीवर हो गया'],
    'On its way to you': ['మీ దగ్గరకు వస్తోంది', 'आपके पास आ रहा है'],
    'Have your handover code ready.': ['మీ హ్యాండోవర్ కోడ్ సిద్ధంగా ఉంచండి.', 'अपना हैंडओवर कोड तैयार रखें।'],
    'Your handover code': ['మీ హ్యాండోవర్ కోడ్', 'आपका हैंडओवर कोड'],
    'Tell this code to the delivery person when you get your prints.': ['మీ ప్రింట్లు అందుకునేటప్పుడు ఈ కోడ్‌ను డెలివరీ చేసేవారికి చెప్పండి.', 'प्रिंट मिलते समय यह कोड डिलीवरी करने वाले को बताइए।'],
    'This order was cancelled. If you already paid, please talk to the shop.': ['ఈ ఆర్డర్ రద్దు అయింది. మీరు ఇప్పటికే చెల్లించి ఉంటే, దయచేసి షాప్‌తో మాట్లాడండి.', 'यह ऑर्डर रद्द हो गया है। अगर आप पहले ही भुगतान कर चुके हैं, तो कृपया दुकान से बात करें।'],
    '— Your print is being prepared for delivery.': ['— మీ ప్రింట్ డెలివరీకి సిద్ధం చేస్తున్నాం.', '— आपका प्रिंट डिलीवरी के लिए तैयार किया जा रहा है।'],
    '⚠️ Please choose where to deliver and type your room, block or landmark.': ['⚠️ ఎక్కడికి డెలివరీ చేయాలో ఎంచుకుని, మీ గది, బ్లాక్ లేదా గుర్తు రాయండి.', '⚠️ कहाँ डिलीवर करना है चुनें और अपना कमरा, ब्लॉक या पहचान की जगह लिखें।'],
    'Delivery is not available right now. You can still order for pick-up.': ['ప్రస్తుతం డెలివరీ అందుబాటులో లేదు. షాప్‌లో తీసుకునేలా ఆర్డర్ ఇవ్వవచ్చు.', 'अभी डिलीवरी उपलब्ध नहीं है। आप दुकान से लेने के लिए ऑर्डर कर सकते हैं।'],
    'That delivery place is not available any more. Please choose another place.': ['ఆ డెలివరీ ప్రదేశం ఇప్పుడు లేదు. దయచేసి మరొక ప్రదేశం ఎంచుకోండి.', 'वह डिलीवरी की जगह अब उपलब्ध नहीं है। कृपया दूसरी जगह चुनें।'],
    'Please tell us your room, block or landmark (3 to 120 characters).': ['దయచేసి మీ గది, బ్లాక్ లేదా గుర్తు చెప్పండి (3 నుండి 120 అక్షరాలు).', 'कृपया अपना कमरा, ब्लॉक या पहचान की जगह बताएँ (3 से 120 अक्षर)।'],
    'Please enter a valid 10-digit phone number so the delivery person can call you.': ['డెలివరీ చేసేవారు మీకు కాల్ చేయడానికి సరైన 10 అంకెల ఫోన్ నంబర్ ఇవ్వండి.', 'कृपया सही 10 अंकों का फ़ोन नंबर दें ताकि डिलीवरी करने वाला आपको कॉल कर सके।'],
    'Delivery orders are paid by UPI before printing.': ['డెలివరీ ఆర్డర్లకు ప్రింట్ చేయడానికి ముందు UPIతో చెల్లించాలి.', 'डिलीवरी ऑर्डर का भुगतान प्रिंट से पहले UPI से करना होता है।'],
    "Couldn't check live price — check connection.": ['ధర చూడలేకపోయాం — ఇంటర్నెట్ చూడండి.', 'दाम पता नहीं चला — इंटरनेट देखें।'],
    'Please enter a valid name and 10-digit phone number.': ['సరైన పేరు, 10 అంకెల ఫోన్ నంబర్ ఇవ్వండి.', 'सही नाम और 10 अंकों का फ़ोन नंबर डालें।'],
    'Please wait until all uploaded files finish preparing.': ['అన్ని ఫైళ్లు సిద్ధమయ్యే వరకు ఆగండి.', 'सभी फ़ाइलें तैयार होने तक रुकें।'],
    'Could not place order — please try again': ['ఆర్డర్ పంపలేకపోయాం — మళ్లీ ప్రయత్నించండి', 'ऑर्डर नहीं भेजा जा सका — फिर कोशिश करें'],
    'Network interrupted while sending your order.': ['ఆర్డర్ పంపేటప్పుడు నెట్‌వర్క్ ఆగింది.', 'ऑर्डर भेजते समय नेटवर्क टूट गया।'],

    'Order Placed': ['ఆర్డర్ నమోదైంది', 'ऑर्डर हो गया'],
    'Show this token at the shop counter.': ['ఈ టోకెన్‌ను షాప్ కౌంటర్‌లో చూపించండి.', 'यह टोकन दुकान के काउंटर पर दिखाएँ।'],
    'Order Token': ['ఆర్డర్ టోకెన్', 'ऑर्डर टोकन'],
    'Uploaded': ['అప్‌లోడ్', 'अपलोड'],
    'Queued': ['వరుసలో', 'कतार में'],
    'Printing': ['ప్రింటింగ్', 'प्रिंटिंग'],
    'Collected': ['తీసుకున్నారు', 'ले लिया'],
    '⚡ Urgent': ['⚡ అత్యవసరం', '⚡ ज़रूरी'],
    '⏫ Express': ['⏫ ఎక్స్‌ప్రెస్', '⏫ एक्सप्रेस'],
    '⏫ Medium': ['⏫ మీడియం', '⏫ मीडियम'],
    'Next in queue': ['తర్వాత మీదే', 'अगला नंबर आपका है'],
    '🔔 We will buzz your phone when it is ready.': ['🔔 సిద్ధం కాగానే మీ ఫోన్‌కు అలర్ట్ పంపుతాం.', '🔔 तैयार होते ही आपके फ़ोन पर अलर्ट भेजेंगे।'],
    'Keep this page open. It will alert you when your print is ready.': ['ఈ పేజీ తెరిచే ఉంచండి. ప్రింట్ సిద్ధం కాగానే అలర్ట్ వస్తుంది.', 'यह पेज खुला रखें। प्रिंट तैयार होते ही अलर्ट मिलेगा।'],
    '🔔 Buzz me when it is ready': ['🔔 సిద్ధం కాగానే నాకు అలర్ట్ పంపండి', '🔔 तैयार होने पर मुझे अलर्ट भेजें'],
    'Your files have been uploaded successfully.': ['మీ ఫైళ్లు అప్‌లోడ్ అయ్యాయి.', 'आपकी फ़ाइलें अपलोड हो गई हैं।'],
    '📋 Your order is in the queue.': ['📋 మీ ఆర్డర్ వరుసలో ఉంది.', '📋 आपका ऑर्डर कतार में है।'],
    '🖨 Currently being printed…': ['🖨 ఇప్పుడు ప్రింట్ అవుతోంది…', '🖨 अभी प्रिंट हो रहा है…'],
    '✅ Ready for collection! Head to the shop.': ['✅ సిద్ధం! షాప్‌కు వచ్చి తీసుకోండి.', '✅ तैयार है! दुकान से ले लें।'],
    '🎉 Order collected. Thank you!': ['🎉 ఆర్డర్ తీసుకున్నారు. ధన్యవాదాలు!', '🎉 ऑर्डर ले लिया गया। धन्यवाद!'],
    '❌ This order was cancelled.': ['❌ ఈ ఆర్డర్ రద్దయింది.', '❌ यह ऑर्डर रद्द हो गया।'],
    '⚠️ An error occurred. Please contact the shop.': ['⚠️ సమస్య వచ్చింది. షాప్ వారిని అడగండి.', '⚠️ कोई दिक्कत हुई। दुकान से संपर्क करें।'],
    '🟡 Verifying UPI': ['🟡 UPI సరిచూస్తున్నాం', '🟡 UPI जाँच हो रही है'],
    '🔴 Unpaid': ['🔴 చెల్లించలేదు', '🔴 भुगतान बाकी'],
    '— Collect your prints at the counter.': ['— కౌంటర్‌లో మీ ప్రింట్లు తీసుకోండి.', '— काउंटर से अपने प्रिंट ले लें।'],
    '— Shop owner will confirm or auto-verify shortly.': ['— షాప్ వారు త్వరలో నిర్ధారిస్తారు.', '— दुकानदार जल्द पुष्टि करेंगे।'],
    'Show UPI QR': ['UPI QR చూపించు', 'UPI QR दिखाएँ'],
    'UPI QR': ['UPI QR', 'UPI QR'],
    'Last 4 digits / UTR (optional)': ['చివరి 4 అంకెలు / UTR (అవసరమైతే)', 'आखिरी 4 अंक / UTR (वैकल्पिक)'],
    '✓ I Paid via UPI': ['✓ UPIతో చెల్లించాను', '✓ UPI से भुगतान कर दिया'],
    '💵 Paying Cash': ['💵 క్యాష్ ఇస్తాను', '💵 कैश दूँगा'],
    '✓ Marked Cash at Counter — shop owner will confirm when collected.': ['✓ కౌంటర్‌లో క్యాష్ అని నమోదైంది — తీసుకునేటప్పుడు షాప్ వారు నిర్ధారిస్తారు.', '✓ काउंटर पर कैश दर्ज हुआ — लेते समय दुकानदार पुष्टि करेंगे।'],
    'Network error — please tap Retry.': ['నెట్‌వర్క్ సమస్య — మళ్లీ ప్రయత్నించండి.', 'नेटवर्क की दिक्कत — फिर कोशिश करें।'],
    'Start New Order': ['కొత్త ఆర్డర్ మొదలుపెట్టండి', 'नया ऑर्डर शुरू करें'],

    'orders ahead of you': ['ఆర్డర్లు మీ ముందు ఉన్నాయి', 'ऑर्डर आपसे पहले हैं'],
    'order ahead of you': ['ఆర్డర్ మీ ముందు ఉంది', 'ऑर्डर आपसे पहले है'],
    'You are next': ['తర్వాత మీ వంతు', 'अगला नंबर आपका है'],
    'Your print starts as soon as the printer is free.': ['ప్రింటర్ ఖాళీ కాగానే మీ ప్రింట్ మొదలవుతుంది.', 'प्रिंटर खाली होते ही आपका प्रिंट शुरू होगा।'],
    'Printing now': ['ఇప్పుడు ప్రింట్ అవుతోంది', 'अभी प्रिंट हो रहा है'],
    'Your pages are coming out of the printer.': ['మీ పేజీలు ప్రింటర్ నుండి వస్తున్నాయి.', 'आपके पेज प्रिंटर से निकल रहे हैं।'],
    'Ready to collect': ['తీసుకోవడానికి సిద్ధం', 'लेने के लिए तैयार'],
    'Show your token at the counter to collect.': ['తీసుకోవడానికి కౌంటర్‌లో మీ టోకెన్ చూపించండి.', 'लेने के लिए काउंटर पर अपना टोकन दिखाएँ।'],
    'Order collected': ['ఆర్డర్ తీసుకున్నారు', 'ऑर्डर ले लिया गया'],
    'Thank you for printing with us.': ['మా దగ్గర ప్రింట్ చేసినందుకు ధన్యవాదాలు.', 'हमारे यहाँ प्रिंट कराने के लिए धन्यवाद।'],
    'Order cancelled': ['ఆర్డర్ రద్దయింది', 'ऑर्डर रद्द हो गया'],
    'Something went wrong': ['ఏదో సమస్య వచ్చింది', 'कुछ गड़बड़ हो गई'],
    'Please ask at the shop counter.': ['దయచేసి షాప్ కౌంటర్‌లో అడగండి.', 'कृपया दुकान के काउंटर पर पूछें।'],
    'Your place': ['మీ స్థానం', 'आपका नंबर'],
    'Estimated wait': ['అంచనా సమయం', 'अनुमानित इंतज़ार'],
    'Under 5 min': ['5 నిమిషాల కంటే తక్కువ', '5 मिनट से कम'],
    'Order details': ['ఆర్డర్ వివరాలు', 'ऑर्डर की जानकारी'],
    'Files': ['ఫైళ్లు', 'फ़ाइलें'],
    'Pages': ['పేజీలు', 'पेज'],
    'Placed at': ['ఆర్డర్ ఇచ్చిన సమయం', 'ऑर्डर का समय'],

    'Orders placed on this device or looked up by Token + Phone.': ['ఈ ఫోన్‌లో ఇచ్చిన ఆర్డర్లు, లేదా టోకెన్ + ఫోన్‌తో వెతికినవి.', 'इस फ़ोन से किए गए या टोकन + फ़ोन से खोजे गए ऑर्डर।'],
    'Token': ['టోకెన్', 'टोकन'],
    'e.g. A-001': ['ఉదా. A-001', 'जैसे A-001'],
    'Phone': ['ఫోన్', 'फ़ोन'],
    '10-digit mobile': ['10 అంకెల మొబైల్', '10 अंकों का मोबाइल'],
    'Track': ['చూడండి', 'देखें'],
    'Loading…': ['లోడ్ అవుతోంది…', 'लोड हो रहा है…'],
    'No orders saved on this device yet. Place an order or enter your Token + Phone above.': ['ఈ ఫోన్‌లో ఇంకా ఆర్డర్లు లేవు. ఆర్డర్ ఇవ్వండి లేదా పైన టోకెన్ + ఫోన్ ఇవ్వండి.', 'इस फ़ोन पर अभी कोई ऑर्डर नहीं है। ऑर्डर करें या ऊपर टोकन + फ़ोन डालें।'],
    'No matching active orders found for this shop.': ['ఈ షాప్‌లో సరిపోయే ఆర్డర్లు లేవు.', 'इस दुकान में कोई मिलता ऑर्डर नहीं मिला।'],
    'Could not load orders': ['ఆర్డర్లు లోడ్ కాలేదు', 'ऑर्डर लोड नहीं हुए'],
    'uploaded': ['అప్‌లోడ్', 'अपलोड'],
    'queued': ['వరుసలో', 'कतार में'],
    'printing': ['ప్రింటింగ్', 'प्रिंटिंग'],
    'ready': ['సిద్ధం', 'तैयार'],
    'collected': ['తీసుకున్నారు', 'ले लिया'],
    'cancelled': ['రద్దయింది', 'रद्द'],
    'failed': ['విఫలమైంది', 'विफल'],
    'Customer:': ['కస్టమర్:', 'ग्राहक:'],
    '• Files:': ['• ఫైళ్లు:', '• फ़ाइलें:'],
    '• Pages:': ['• పేజీలు:', '• पेज:'],
    'Total:': ['మొత్తం:', 'कुल:'],
    '✅ Ready for pickup at counter!': ['✅ కౌంటర్‌లో తీసుకోవడానికి సిద్ధం!', '✅ काउंटर पर लेने के लिए तैयार!'],
    'Enter your Order Token and 10-digit Phone number.': ['మీ ఆర్డర్ టోకెన్, 10 అంకెల ఫోన్ నంబర్ ఇవ్వండి.', 'अपना ऑर्डर टोकन और 10 अंकों का फ़ोन नंबर डालें।'],
    'No order matched that Token + Phone at this shop.': ['ఆ టోకెన్ + ఫోన్‌తో ఆర్డర్ దొరకలేదు.', 'उस टोकन + फ़ोन से कोई ऑर्डर नहीं मिला।'],

    'ID card: front side': ['ID కార్డ్: ముందు వైపు', 'ID कार्ड: आगे का हिस्सा'],
    'ID card: back side': ['ID కార్డ్: వెనుక వైపు', 'ID कार्ड: पीछे का हिस्सा'],
    '✕ Close': ['✕ మూసివేయి', '✕ बंद करें'],
    'Drag to move and zoom until the card fills the box.': ['కార్డ్ బాక్స్ నిండే వరకు జరిపి, జూమ్ చేయండి.', 'कार्ड को खिसकाएँ और ज़ूम करें ताकि बॉक्स भर जाए।'],
    'Zoom': ['జూమ్', 'ज़ूम'],
    '⟳ Rotate': ['⟳ తిప్పండి', '⟳ घुमाएँ'],
    '📷 Choose front photo': ['📷 ముందు వైపు ఫోటో ఎంచుకోండి', '📷 आगे की फ़ोटो चुनें'],
    '📷 Choose back photo': ['📷 వెనుక వైపు ఫోటో ఎంచుకోండి', '📷 पीछे की फ़ोटो चुनें'],
    'Change photo': ['ఫోటో మార్చండి', 'फ़ोटो बदलें'],
    'Next: back side →': ['తర్వాత: వెనుక వైపు →', 'अगला: पीछे का हिस्सा →'],
    '✓ Add to order': ['✓ ఆర్డర్‌లో చేర్చండి', '✓ ऑर्डर में जोड़ें'],
    'Could not open that photo. Choose a JPG or PNG.': ['ఆ ఫోటో తెరవలేకపోయాం. JPG లేదా PNG ఎంచుకోండి.', 'वह फ़ोटो नहीं खुली। JPG या PNG चुनें।'],
    'Could not make the page. Please try again.': ['పేజీ తయారు కాలేదు. మళ్లీ ప్రయత్నించండి.', 'पेज नहीं बना। फिर कोशिश करें।'],
  };

  // Lines with numbers or names in them. $1 and $2 are kept (and translated if known).
  const PATTERNS = [
    [/^(\d+) pages?$/, ['$1 పేజీలు', '$1 पेज']],
    [/^(.+?) • (\d+) pages?$/, ['$1 • $2 పేజీలు', '$1 • $2 पेज']],
    [/^✓ Ready \((\d+)p\)$/, ['✓ సిద్ధం ($1 పేజీలు)', '✓ तैयार ($1 पेज)']],
    [/^↑ (\d+)% • (.+)$/, ['↑ $1% • $2', '↑ $1% • $2']],
    [/^Signal paused — retrying in (\d+)s$/, ['సిగ్నల్ ఆగింది — $1 సెకన్లలో మళ్లీ ప్రయత్నిస్తాం', 'सिग्नल रुका — $1 सेकंड में फिर कोशिश होगी']],
    [/^Upload failed \((\d+)\)$/, ['అప్‌లోడ్ కాలేదు ($1)', 'अपलोड नहीं हुआ ($1)']],
    [/^Upload interrupted \((\d+)\)$/, ['అప్‌లోడ్ ఆగింది ($1)', 'अपलोड रुक गया ($1)']],
    [/^"(.+)" exceeds (\d+) MB limit\.$/, ['"$1" $2 MB కంటే పెద్దది.', '"$1" $2 MB से बड़ी है।']],
    [/^Total job size would exceed (\d+) MB\.$/, ['ఆర్డర్ మొత్తం సైజు $1 MB దాటుతుంది.', 'ऑर्डर का कुल साइज़ $1 MB से ज़्यादा है।']],
    [/^Maximum (\d+) files per order\.$/, ['ఒక ఆర్డర్‌కు గరిష్టంగా $1 ఫైళ్లు.', 'एक ऑर्डर में अधिकतम $1 फ़ाइलें।']],
    [/^Minimum order charge: ₹(.+)$/, ['కనీస ఆర్డర్ ఛార్జీ: ₹$1', 'कम से कम ऑर्डर शुल्क: ₹$1']],
    [/^Normal (\d+)gsm$/, ['సాధారణ $1gsm', 'साधारण $1gsm']],
    [/^Glossy (\d+)gsm$/, ['గ్లాసీ $1gsm', 'ग्लॉसी $1gsm']],
    [/^(.+) \(\+₹(.+)\)$/, ['$1 (+₹$2)', '$1 (+₹$2)']],
    [/^📱 Counter pickup updates linked to (.+)\.$/, ['📱 ఈ ఆర్డర్ $1 నంబర్‌కు లింక్ అయింది.', '📱 यह ऑर्डर $1 नंबर से जुड़ा है।']],
    [/^About (\d+) min$/, ['సుమారు $1 నిమిషాలు', 'लगभग $1 मिनट']],
    [/^About (\d+) hr (\d+) min$/, ['సుమారు $1 గంట $2 నిమిషాలు', 'लगभग $1 घंटा $2 मिनट']],
    [/^About (\d+) hr$/, ['సుమారు $1 గంట', 'लगभग $1 घंटा']],
    [/^Orders ahead of you: (\d+)$/, ['మీ ముందు ఉన్న ఆర్డర్లు: $1', 'आपसे पहले ऑर्डर: $1']],
    [/^✅ PAID(.*)$/, ['✅ చెల్లించారు$1', '✅ भुगतान हो गया$1']],
    [/^Payment Confirmed \(₹(.+)\)$/, ['చెల్లింపు అందింది (₹$1)', 'भुगतान मिल गया (₹$1)']],
    [/^UPI payment submitted \(₹(.+)\)$/, ['UPI చెల్లింపు పంపారు (₹$1)', 'UPI भुगतान भेजा गया (₹$1)']],
    [/^🛵 Pay first — ₹(.+)$/, ['🛵 ముందు చెల్లించండి — ₹$1', '🛵 पहले भुगतान करें — ₹$1']],
    [/^💳 Counter Payment — ₹(.+)$/, ['💳 కౌంటర్ చెల్లింపు — ₹$1', '💳 काउंटर भुगतान — ₹$1']],
    [/^📲 Pay ₹(.+) via UPI App$/, ['📲 UPI యాప్‌తో ₹$1 చెల్లించండి', '📲 UPI ऐप से ₹$1 दें']],
    [/^📲 Pay ₹(.+) UPI$/, ['📲 ₹$1 UPI చెల్లించండి', '📲 ₹$1 UPI से दें']],
    [/^Token: (.+)$/, ['టోకెన్: $1', 'टोकन: $1']],
    [/^⚠️ (.+)$/, ['⚠️ $1', '⚠️ $1']],
    [/^❌ (.+)$/, ['❌ $1', '❌ $1']],
  ];

  const SKIP = '#lang-bar, script, style, .file-name, .token, #shop-name-header, #shop-logo-wrap, [data-no-i18n]';
  const ATTRS = ['placeholder', 'title', 'aria-label', 'alt'];
  let lang = 'en';
  try { lang = localStorage.getItem('varna_lang') || (navigator.language || 'en').slice(0, 2); } catch (_) {}
  if (lang !== 'te' && lang !== 'hi') lang = 'en';

  function lookup(text) {
    const col = lang === 'te' ? 0 : 1;
    if (Object.prototype.hasOwnProperty.call(WORDS, text)) return WORDS[text][col];
    for (const [re, out] of PATTERNS) {
      const m = text.match(re);
      if (m) return out[col].replace(/\$(\d)/g, (_, i) => lookup(m[i]) ?? m[i]);
    }
    return null;
  }

  function translate(text) {
    const core = text.trim();
    if (lang === 'en' || !core) return text;
    const hit = lookup(core);
    return hit === null ? text : text.replace(core, () => hit);
  }

  // Remember the English next to what we show, so the language can be switched back.
  function apply(store, key, current, write) {
    let entry = store[key];
    if (!entry || entry.shown !== current) entry = store[key] = { en: current };
    entry.shown = translate(entry.en);
    if (entry.shown !== current) write(entry.shown);
  }

  function walk(node) {
    if (node.nodeType === Node.TEXT_NODE) {
      if (node.parentElement && !node.parentElement.closest(SKIP)) {
        apply(node._i18n || (node._i18n = {}), 'text', node.nodeValue, v => { node.nodeValue = v; });
      }
      return;
    }
    if (node.nodeType !== Node.ELEMENT_NODE || node.closest(SKIP)) return;
    for (const name of ATTRS) {
      if (node.hasAttribute(name)) {
        apply(node._i18n || (node._i18n = {}), name, node.getAttribute(name), v => node.setAttribute(name, v));
      }
    }
    node.childNodes.forEach(walk);
  }

  function setLanguage(next) {
    lang = next;
    document.documentElement.lang = next;
    try { localStorage.setItem('varna_lang', next); } catch (_) {}
    walk(document.body);
    document.querySelectorAll('#lang-bar button').forEach(b => {
      b.className = 'btn btn-sm ' + (b.dataset.lang === next ? 'btn-primary' : 'btn-secondary');
    });
  }

  const bar = document.createElement('div');
  bar.id = 'lang-bar';
  bar.style.cssText = 'display:flex;justify-content:flex-end;gap:6px;margin-bottom:10px;';
  [['en', 'English'], ['te', 'తెలుగు'], ['hi', 'हिंदी']].forEach(([code, label]) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.dataset.lang = code;
    b.textContent = label;
    b.onclick = () => setLanguage(code);
    bar.appendChild(b);
  });
  (document.querySelector('.container') || document.body).prepend(bar);

  new MutationObserver(changes => changes.forEach(c => {
    if (c.type === 'childList') c.addedNodes.forEach(walk);
    else walk(c.target);
  })).observe(document.body, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ATTRS });

  setLanguage(lang);
})();
