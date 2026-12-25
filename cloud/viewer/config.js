// 외부 저장소(Supabase) 주소와 공개용 키. 이 두 값은 공개되어도 되는 값이다.
// 표는 잠겨 있고, 연결 코드를 아는 사람만 그 장치의 값을 읽을 수 있다.
//
// 주소나 키를 바꿀 때 함께 고칠 곳:
//   - 장치 프로그램: src/flowrig/cloud.py 의 DEFAULT_URL / DEFAULT_KEY (같은 값이어야 한다)
//   - vercel.json 의 connect-src: 주소가 *.supabase.co 가 아니게 되면 그 주소를 넣는다
window.FLOWRIG_CLOUD = {
  url: "https://ddnrfitylzysqlyvrorw.supabase.co",
  key: "sb_publishable_Ga3lIIQ4yOUo_2LE-Vo_wQ_KBgfBV0Y",
};
